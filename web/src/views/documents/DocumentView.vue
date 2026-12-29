<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import DOMPurify from 'dompurify'
import { useEditor, EditorContent } from '@tiptap/vue-3'
import StarterKit from '@tiptap/starter-kit'
import Image from '@tiptap/extension-image'
import TiptapLink from '@tiptap/extension-link'
import { TableKit } from '@tiptap/extension-table'
import type { EditorView } from '@tiptap/pm/view'
import type { Slice } from '@tiptap/pm/model'
import { TextSelection } from '@tiptap/pm/state'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  ArrowLeft,
  Download,
  Grid,
  Link as LinkIcon,
  List,
  MagicStick,
  Minus,
  MoreFilled,
  Paperclip,
  Picture,
  Plus,
  Refresh,
  RefreshLeft,
  RefreshRight,
  Remove,
  Switch,
  UploadFilled
} from '@element-plus/icons-vue'
import { useRoute, useRouter } from 'vue-router'

import { filesApi } from '@/api/files'
import DocumentEmbedDialog from '@/components/DocumentEmbedDialog.vue'
import DocumentImagePreview from '@/components/DocumentImagePreview.vue'
import DocumentOutline from '@/components/DocumentOutline.vue'
import { useSettingsStore } from '@/stores/settingsStore'
import type { DocumentContent, DocumentFormat } from '@/types/files'
import { ensureAttachmentFolder } from '@/utils/documentAttachments'
import { serializeMarkdownDocument, type ProseMirrorNode } from '@/utils/documentMarkdown'
import {
  addOutlineIdsToHtml,
  applyOutlineIdsToContainer,
  buildHtmlOutline,
  buildHtmlSourceOutline,
  buildMarkdownOutline
} from '@/utils/documentOutline'
import { exportOptions } from '@/utils/exportOptions'
import { saveBlobResponse } from '@/utils/download'
import { extractDocumentImageFileId } from '@/utils/documentMedia'
import { buildReadSections } from '@/utils/documentReading'
import { getEmbedToken, resolveEmbedUrls, stripEmbedTokens } from '@/utils/embedFiles'
import { renderMarkdown } from '@/utils/markdown'
import { beautifyText } from '@/utils/textBeautify'

// AI is an optional editing tool. Keep its view and API client out of the
// initial reading bundle until the user explicitly opens the workbench.
const AiAssistantPanel = defineAsyncComponent(() => import('@/components/AiAssistantPanel.vue'))

type DocumentMode = 'read' | 'edit' | 'source'

const DEFAULT_READ_FONT_SIZE = 15
const MIN_READ_FONT_SIZE = 12
const MAX_READ_FONT_SIZE = 24
const LARGE_DOCUMENT_SIZE_BYTES = 512 * 1024
const RICH_EDITOR_CONFIRM_SIZE_BYTES = 2 * 1024 * 1024

const route = useRoute()
const router = useRouter()
const settingsStore = useSettingsStore()
const documentContent = ref<DocumentContent | null>(null)
const sourceContent = ref('')
const mode = ref<DocumentMode>('read')
const readFontSize = ref(DEFAULT_READ_FONT_SIZE)
const readSectionIndex = ref(0)
const sectionLoading = ref(false)
const aiPanelOpen = ref(false)
const loading = ref(false)
const saving = ref(false)
const converting = ref(false)
const exporting = ref(false)
const editorLoading = ref(false)
const convertVisible = ref(false)
const outlineDrawerVisible = ref(false)
const editorVersion = ref(0)
const toolbarVersion = ref(0)
const activeOutlineId = ref('')
const canvasRef = ref<HTMLElement | null>(null)
const sourceRef = ref<HTMLTextAreaElement | null>(null)
const safeRenderedHtml = ref('')
const selectedText = ref('')
const embedDialogVisible = ref(false)
const embedDialogMode = ref<'image' | 'file'>('image')
const imagePreviewVisible = ref(false)
const imagePreviewLoading = ref(false)
const imagePreviewUrl = ref('')
const imagePreviewTitle = ref('')
const headingSelector = 'h1, h2, h3, h4, h5, h6'
const convertForm = ref<{ target_format: DocumentFormat; target_name: string }>({
  target_format: 'html',
  target_name: ''
})
let editorContentRequestId = 0
let documentLoadRequestId = 0
let renderedEmbedObserver: IntersectionObserver | null = null

const fileId = computed(() => (typeof route.params.fileId === 'string' ? route.params.fileId : ''))
const fromPathId = computed(() => {
  const pathId = route.query.pathId
  return typeof pathId === 'string' ? pathId : undefined
})
const documentFormatText = computed(() => {
  const format = documentContent.value?.document_format
  if (format === 'markdown') {
    return 'Markdown'
  }
  if (format === 'html') {
    return 'HTML'
  }
  return '纯文本'
})
const showToolbar = computed(() => mode.value === 'edit' && documentContent.value?.document_format !== 'plain_text')
const outlineItems = computed(() => {
  const currentDocument = documentContent.value
  if (!currentDocument || currentDocument.document_format === 'plain_text') {
    return []
  }
  if (mode.value === 'source') {
    if (currentDocument.document_format === 'markdown') {
      return buildMarkdownOutline(sourceContent.value)
    }
    return buildHtmlSourceOutline(sourceContent.value)
  }
  if (mode.value === 'edit') {
    editorVersion.value
    return buildHtmlOutline(editor.value?.getHTML() ?? '')
  }
  if (currentDocument.read_sections) {
    return currentDocument.read_sections.map((section, index) => ({
      id: `read-section-${index}`,
      title: section.title,
      level: Math.min(Math.max(section.level, 1), 6) as 1 | 2 | 3 | 4 | 5 | 6,
      sourceLine: section.source_line
    }))
  }
  if (currentDocument.document_format === 'markdown') {
    return buildMarkdownOutline(sourceContent.value)
  }
  return buildHtmlOutline(safeRenderedHtml.value)
})
const showOutline = computed(() => documentContent.value?.document_format !== 'plain_text')
const showAiAssistant = computed(() => mode.value === 'edit' && aiPanelOpen.value)
const readSections = computed(() => {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    return []
  }
  if (currentDocument.read_sections) {
    return currentDocument.read_sections.map((section, index) => ({
      title: section.title,
      sourceLine: section.source_line,
      content: index === readSectionIndex.value ? sourceContent.value : ''
    }))
  }
  return buildReadSections(sourceContent.value, currentDocument.document_format)
})
const activeReadSection = computed(() => readSections.value[readSectionIndex.value] ?? readSections.value[0])
const readSectionLabel = computed(() => {
  const section = activeReadSection.value
  return section ? `${readSectionIndex.value + 1} / ${readSections.value.length} · ${section.title}` : ''
})
const readDetectionText = computed(() => {
  const detectedBy = documentContent.value?.read_sections?.[0]?.detected_by
  const labels: Record<string, string> = {
    markdown: '原生标题',
    html: '原生标题',
    pattern: '自动识别',
    paragraph_fallback: '按段落分组'
  }
  return labels[detectedBy ?? ''] ?? '自动识别'
})
const isLargeDocument = computed(() => (documentContent.value?.size_bytes ?? 0) >= LARGE_DOCUMENT_SIZE_BYTES)
const requiresRichEditorConfirm = computed(() => (documentContent.value?.size_bytes ?? 0) >= RICH_EDITOR_CONFIRM_SIZE_BYTES)
const largeDocumentHint = computed(() => {
  if (!isLargeDocument.value) {
    return ''
  }
  if (requiresRichEditorConfirm.value) {
    return '当前文档较大，已默认使用快速阅读；源码模式适合快速修改，富文本编辑需要额外准备时间。'
  }
  return '当前文档较大，已默认使用快速阅读；进入编辑时会按需准备富文本编辑器。'
})

const toolbarActive = computed(() => {
  toolbarVersion.value
  const editorInstance = editor.value
  if (!editorInstance) {
    return {
      bold: false,
      italic: false,
      strike: false,
      code: false,
      bulletList: false,
      orderedList: false,
      blockquote: false,
      codeBlock: false,
      link: false,
      table: false
    }
  }
  return {
    bold: editorInstance.isActive('bold'),
    italic: editorInstance.isActive('italic'),
    strike: editorInstance.isActive('strike'),
    code: editorInstance.isActive('code'),
    bulletList: editorInstance.isActive('bulletList'),
    orderedList: editorInstance.isActive('orderedList'),
    blockquote: editorInstance.isActive('blockquote'),
    codeBlock: editorInstance.isActive('codeBlock'),
    link: editorInstance.isActive('link'),
    table: editorInstance.isActive('table')
  }
})

const headingLevel = computed({
  get: () => {
    toolbarVersion.value
    if (!editor.value?.isActive('heading')) {
      return 0
    }
    const attrs = editor.value.getAttributes('heading') as { level?: number }
    return Number(attrs.level ?? 1)
  },
  set: (level: number) => {
    if (level === 0) {
      editor.value?.chain().focus().setParagraph().run()
    } else {
      editor.value?.chain().focus().toggleHeading({ level: level as 1 | 2 | 3 | 4 | 5 | 6 }).run()
    }
  }
})

const editor = useEditor({
  extensions: [
    StarterKit,
    TiptapLink.configure({
      openOnClick: false
    }),
    Image,
    TableKit
  ],
  editable: true,
  content: '',
  editorProps: {
    handlePaste: handlePasteImages,
    handleDrop: handleDropImages
  },
  onCreate() {
    toolbarVersion.value += 1
  },
  onUpdate() {
    editorVersion.value += 1
    toolbarVersion.value += 1
    void nextTick(applyEditorOutlineIds)
  },
  onSelectionUpdate() {
    toolbarVersion.value += 1
    updateSelectedText()
  }
})

function backToFolder() {
  void router.push({
    name: 'folder',
    params: {
      pathId: fromPathId.value ?? 'root'
    }
  })
}

async function setMode(nextMode: DocumentMode) {
  const previousMode = mode.value
  if (nextMode === 'edit' && previousMode !== 'edit' && requiresRichEditorConfirm.value) {
    try {
      await ElMessageBox.confirm(
        '当前文档超过 2MB，富文本编辑器准备时间可能较长。建议使用源码模式进行快速修改，是否继续进入富文本编辑？',
        '大文档编辑',
        {
          type: 'warning',
          confirmButtonText: '继续编辑',
          cancelButtonText: '留在当前模式'
        }
      )
    } catch {
      return
    }
  }
  if (previousMode === 'edit' && nextMode !== 'edit') {
    sourceContent.value = currentSaveContent()
    // Keep the unsaved work in the source buffer, then release Tiptap's full
    // ProseMirror tree while the user reads or works in source mode.
    editor.value?.commands.clearContent()
    selectedText.value = ''
  }
  mode.value = nextMode
  if ((nextMode === 'edit' || nextMode === 'source') && previousMode === 'read') {
    await loadDocument()
    return
  }
  if (nextMode === 'edit') {
    disconnectRenderedEmbedObserver()
    await prepareEditorContent()
  }
  if (nextMode === 'read') {
    await loadDocument(0)
    return
  }
  if (nextMode === 'source') {
    disconnectRenderedEmbedObserver()
    void nextTick(resizeSourceTextarea)
  }
  activeOutlineId.value = outlineItems.value[0]?.id ?? ''
}

function escapeHtml(value: string) {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;')
}

function handleModeChange(value: string | number | boolean | undefined) {
  if (value === 'read' || value === 'edit' || value === 'source') {
    void setMode(value)
  }
}

function openAiAssistant() {
  aiPanelOpen.value = true
}

function closeAiAssistant() {
  aiPanelOpen.value = false
}

function decreaseReadFontSize() {
  readFontSize.value = Math.max(MIN_READ_FONT_SIZE, readFontSize.value - 1)
}

function increaseReadFontSize() {
  readFontSize.value = Math.min(MAX_READ_FONT_SIZE, readFontSize.value + 1)
}

function updateSelectedText() {
  if (mode.value === 'source') {
    const textarea = sourceRef.value
    if (!textarea || textarea.selectionStart === textarea.selectionEnd) {
      selectedText.value = ''
      return
    }
    selectedText.value = textarea.value.slice(textarea.selectionStart, textarea.selectionEnd).trim()
    return
  }

  if (mode.value === 'edit') {
    const editorInstance = editor.value
    const selection = editorInstance?.state.selection
    if (!editorInstance || !selection || selection.empty) {
      selectedText.value = ''
      return
    }
    selectedText.value = editorInstance.state.doc.textBetween(selection.from, selection.to, '\n').trim()
    return
  }

  const selection = window.getSelection()
  const container = canvasRef.value
  if (!selection || selection.rangeCount === 0 || !container) {
    selectedText.value = ''
    return
  }
  const anchorNode = selection.anchorNode
  const focusNode = selection.focusNode
  if (
    (anchorNode && !container.contains(anchorNode)) ||
    (focusNode && !container.contains(focusNode))
  ) {
    selectedText.value = ''
    return
  }
  selectedText.value = selection.toString().trim()
}

function handleSummaryWritten(_summary: string) {
  return
}

async function setEditorContentFromSource() {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    return
  }
  const sourceSnapshot = sourceContent.value
  const requestId = ++editorContentRequestId
  let html = ''
  if (currentDocument.document_format === 'markdown') {
    html = renderMarkdown(sourceSnapshot)
  } else if (currentDocument.document_format === 'html') {
    html = sourceSnapshot
  } else {
    html = sourceSnapshot
      .split(/\r?\n/)
      .map((line) => `<p>${escapeHtml(line) || '<br>'}</p>`)
      .join('')
  }
  const resolved = await resolveEmbedUrls(html)
  if (
    requestId !== editorContentRequestId ||
    documentContent.value?.file_id !== currentDocument.file_id ||
    sourceContent.value !== sourceSnapshot
  ) {
    return
  }
  editor.value?.commands.setContent(resolved)
  editorVersion.value += 1
  await nextTick()
  applyEditorOutlineIds()
  resizeSourceTextarea()
}

async function prepareEditorContent() {
  editorLoading.value = true
  try {
    await setEditorContentFromSource()
  } finally {
    editorLoading.value = false
  }
}

function renderPlainTextHtml(content: string) {
  const paragraphs = escapeHtml(content).split(/\r?\n/) || ['']
  return paragraphs.map((line) => `<p>${line || '<br>'}</p>`).join('\n')
}

async function renderReadableHtml(html: string) {
  safeRenderedHtml.value = addOutlineIdsToHtml(stripEmbedTokens(html))
  await nextTick()
  observeRenderedEmbeds()
}

async function refreshRenderedHtml() {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    safeRenderedHtml.value = ''
    disconnectRenderedEmbedObserver()
    return
  }
  // Read mode intentionally only transforms and mounts one chapter/paragraph
  // group. Edit/source modes continue to work against the complete document.
  const content = activeReadSection.value?.content ?? sourceContent.value
  const canUseCachedRender = readSections.value.length === 1 && content === currentDocument.content
  if (currentDocument.document_format === 'markdown') {
    const rendered = canUseCachedRender && currentDocument.rendered_html
      ? currentDocument.rendered_html
      : renderMarkdown(content)
    await renderReadableHtml(rendered)
    return
  }
  if (currentDocument.document_format === 'html') {
    const rendered = canUseCachedRender && currentDocument.rendered_html
      ? currentDocument.rendered_html
      : content
    await renderReadableHtml(DOMPurify.sanitize(rendered))
    return
  }
  const rendered = canUseCachedRender && currentDocument.rendered_html
    ? currentDocument.rendered_html
    : renderPlainTextHtml(content)
  await renderReadableHtml(DOMPurify.sanitize(rendered))
}

async function loadDocument(readSection?: number) {
  if (!fileId.value) {
    documentContent.value = null
    sourceContent.value = ''
    safeRenderedHtml.value = ''
    editorContentRequestId += 1
    disconnectRenderedEmbedObserver()
    return
  }

  let requestId = 0
  loading.value = true
  try {
    const requestedFileId = fileId.value
    requestId = ++documentLoadRequestId
    const nextMode = documentContent.value?.file_id === requestedFileId ? mode.value : 'read'
    const response = await filesApi.getDocument(
      fileId.value,
      nextMode === 'read' ? { readSection: readSection ?? 0 } : {}
    )
    if (fileId.value !== requestedFileId || requestId !== documentLoadRequestId) {
      return
    }
    documentContent.value = response
    sourceContent.value = response.content
    readSectionIndex.value = response.active_section_index ?? 0
    activeOutlineId.value = ''
    mode.value = nextMode
    editorContentRequestId += 1
    if (nextMode === 'edit') {
      await prepareEditorContent()
    } else if (nextMode === 'read') {
      await refreshRenderedHtml()
    } else {
      await nextTick()
      resizeSourceTextarea()
    }
    activeOutlineId.value = outlineItems.value[0]?.id ?? ''
  } finally {
    if (requestId === documentLoadRequestId) {
      loading.value = false
    }
  }
}

function currentSaveContent() {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    return ''
  }
  let content = ''
  if (mode.value === 'source') {
    content = sourceContent.value
  } else if (mode.value === 'edit') {
    if (currentDocument.document_format === 'html') {
      content = editor.value?.getHTML() ?? sourceContent.value
    } else if (currentDocument.document_format === 'markdown') {
      content = serializeMarkdownDocument(editor.value?.getJSON() as ProseMirrorNode | undefined)
    } else {
      content = editor.value?.getText() ?? sourceContent.value
    }
  } else {
    content = sourceContent.value
  }
  return stripEmbedTokens(content)
}

async function saveDocument() {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    return
  }

  saving.value = true
  try {
    const response = await filesApi.saveDocument(
      currentDocument.file_id,
      {
        document_format: currentDocument.document_format,
        content: currentSaveContent()
      }
    )
    documentContent.value = response
    sourceContent.value = response.content
    if (mode.value === 'edit') {
      editorVersion.value += 1
      toolbarVersion.value += 1
      await nextTick()
      applyEditorOutlineIds()
    } else if (mode.value === 'read') {
      await refreshRenderedHtml()
    } else {
      await nextTick()
      resizeSourceTextarea()
    }
    activeOutlineId.value = outlineItems.value[0]?.id ?? ''
    ElMessage.success('文档已保存')
  } finally {
    saving.value = false
  }
}

async function exportDocument() {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    return
  }

  exporting.value = true
  try {
    const target = currentDocument
    const mode = await exportOptions([target])
    if (!mode) return
    const response = mode === 'original'
      ? await filesApi.exportFile(target.file_id)
      : await filesApi.exportFiles([target.file_id], mode)
    saveBlobResponse(response, mode === 'original' ? target.original_name : target.original_name + '.zip')
    ElMessage.success('文件已开始导出')
  } finally {
    exporting.value = false
  }
}

async function beautifyDocument() {
  const currentDocument = documentContent.value
  if (!currentDocument || mode.value === 'read') {
    return
  }

  const original = currentSaveContent()
  const formatted = beautifyText(original, currentDocument.document_format)
  if (formatted === original) {
    ElMessage.info('文本已符合规范，无需整理')
    return
  }

  const ruleDescriptions: Record<DocumentFormat, string> = {
    plain_text: '统一换行符、去除首尾空白、清理行尾空格、把单个换行补成空行、折叠多余空行',
    markdown: '统一换行符、去除首尾空白、折叠多余空行（代码块内部保持不变）',
    html: '统一换行符、去除首尾空白'
  }
  try {
    await ElMessageBox.confirm(
      `将整理当前文本：${ruleDescriptions[currentDocument.document_format]}。`,
      '整理文本',
      {
        type: 'warning',
        confirmButtonText: '应用',
        cancelButtonText: '取消'
      }
    )
  } catch {
    return
  }

  sourceContent.value = formatted
  if (mode.value === 'edit') {
    await setEditorContentFromSource()
  } else {
    await nextTick()
    resizeSourceTextarea()
  }
  ElMessage.success('整理完成')
}

function applyEditorOutlineIds() {
  if (mode.value !== 'edit') {
    return
  }
  applyOutlineIdsToContainer(canvasRef.value?.querySelector('.ProseMirror') ?? null)
}

async function selectReadSection(index: number) {
  const nextIndex = Math.min(Math.max(index, 0), Math.max(readSections.value.length - 1, 0))
  if (nextIndex === readSectionIndex.value || sectionLoading.value) {
    return
  }
  sectionLoading.value = true
  try {
    await loadDocument(nextIndex)
    await nextTick()
    const readingStart = canvasRef.value?.querySelector<HTMLElement>('.document-view__reading-content')
    readingStart?.scrollIntoView({ block: 'start', behavior: 'auto' })
  } finally {
    sectionLoading.value = false
  }
}

async function scrollToOutline(id: string, index = -1) {
  const container = canvasRef.value
  if (!container) {
    return
  }

  if (mode.value === 'source') {
    scrollSourceToOutline(id)
    return
  }

  if (mode.value === 'read') {
    const item = outlineItems.value[index] ?? outlineItems.value.find((outlineItem) => outlineItem.id === id)
    if (item) {
      const matchedSection = item.sourceLine === undefined
        ? readSections.value.findIndex((section) => section.title === item.title)
        : readSections.value.reduce((matched, section, sectionIndex) => (
          section.sourceLine <= item.sourceLine! ? sectionIndex : matched
        ), 0)
      await selectReadSection(matchedSection < 0 ? 0 : matchedSection)
      await nextTick()
    }
  }

  const target = findOutlineTarget(container, id, index)
  if (!target) {
    return
  }

  activeOutlineId.value = id
  scrollElementIntoCanvas(container, target)
}

function navigateOutline(id: string, index = -1) {
  void scrollToOutline(id, index)
  outlineDrawerVisible.value = false
}

function updateActiveOutline() {
  const container = canvasRef.value
  if (!container || outlineItems.value.length === 0) {
    activeOutlineId.value = ''
    return
  }

  if (mode.value === 'source') {
    updateActiveSourceOutline(container)
    return
  }

  const headings = outlineItems.value
    .map((item, index) => {
      const element = findOutlineTarget(container, item.id, index)
      if (!element) {
        return null
      }
      const top = element.getBoundingClientRect().top - container.getBoundingClientRect().top + container.scrollTop
      return { id: item.id, top }
    })
    .filter((item): item is { id: string; top: number } => item !== null)

  const current = headings
    .filter((heading) => heading.top <= container.scrollTop + 32)
    .at(-1)

  activeOutlineId.value = current?.id ?? headings[0]?.id ?? ''
}

function findOutlineTarget(container: HTMLElement, id: string, index = -1) {
  const headings = Array.from(container.querySelectorAll<HTMLElement>(headingSelector))
  if (index >= 0 && headings[index]) {
    return headings[index]
  }

  const selector = typeof CSS !== 'undefined' && CSS.escape ? `#${CSS.escape(id)}` : `[data-outline-id="${id}"]`
  return container.querySelector<HTMLElement>(selector)
}

function scrollElementIntoCanvas(container: HTMLElement, target: HTMLElement) {
  const targetTop = target.getBoundingClientRect().top - container.getBoundingClientRect().top + container.scrollTop
  const canScrollCanvas = container.scrollHeight > container.clientHeight + 1

  if (canScrollCanvas) {
    container.scrollTo({
      top: targetTop - 14,
      behavior: 'smooth'
    })
    return
  }

  target.scrollIntoView({
    behavior: 'smooth',
    block: 'start'
  })
}

function scrollSourceToOutline(id: string) {
  const textarea = sourceRef.value
  const item = outlineItems.value.find((outlineItem) => outlineItem.id === id)
  if (!textarea || item?.sourceLine === undefined) {
    return
  }

  const lineHeight = Number.parseFloat(getComputedStyle(textarea).lineHeight) || 24
  activeOutlineId.value = id
  textarea.scrollTo({
    top: item.sourceLine * lineHeight,
    behavior: 'smooth'
  })
  focusSourceLine(item.sourceLine)
}

function updateActiveSourceOutline(container: HTMLElement) {
  const textarea = sourceRef.value
  if (!textarea) {
    activeOutlineId.value = outlineItems.value[0]?.id ?? ''
    return
  }

  const lineHeight = Number.parseFloat(getComputedStyle(textarea).lineHeight) || 24
  const scrollTop = textarea.scrollHeight > textarea.clientHeight + 1 ? textarea.scrollTop : container.scrollTop
  const currentLine = Math.max(0, Math.floor((scrollTop + 20) / lineHeight))
  const current = outlineItems.value
    .filter((item) => item.sourceLine !== undefined && item.sourceLine <= currentLine)
    .at(-1)

  activeOutlineId.value = current?.id ?? outlineItems.value[0]?.id ?? ''
}

function focusSourceLine(line: number) {
  const textarea = sourceRef.value
  if (!textarea) {
    return
  }

  const lines = sourceContent.value.split(/\r?\n/)
  const start = lines.slice(0, line).reduce((offset, currentLine) => offset + currentLine.length + 1, 0)
  textarea.focus()
  textarea.setSelectionRange(start, start)
}

function resizeSourceTextarea() {
  const textarea = sourceRef.value
  if (!textarea) {
    return
  }

  textarea.style.height = ''
}

function openConvertDialog() {
  const currentFormat = documentContent.value?.document_format
  convertForm.value = {
    target_format: currentFormat === 'html' ? 'markdown' : 'html',
    target_name: ''
  }
  convertVisible.value = true
}

async function convertDocument() {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    return
  }

  converting.value = true
  try {
    const converted = await filesApi.convertDocument(
      currentDocument.file_id,
      {
        target_format: convertForm.value.target_format,
        target_name: convertForm.value.target_name.trim() || null
      }
    )
    convertVisible.value = false
    ElMessage.success('已生成转换后的新文件')
    void router.push({
      name: 'document',
      params: {
        fileId: converted.file_id
      },
      query: {
        pathId: converted.path_id
      }
    })
  } finally {
    converting.value = false
  }
}

function toggleMark(mark: 'bold' | 'italic' | 'strike' | 'code') {
  const commands = editor.value?.chain().focus()
  if (!commands) {
    return
  }
  if (mark === 'bold') {
    commands.toggleBold()
  } else if (mark === 'italic') {
    commands.toggleItalic()
  } else if (mark === 'strike') {
    commands.toggleStrike()
  } else {
    commands.toggleCode()
  }
  commands.run()
}

function toggleList(type: 'bulletList' | 'orderedList') {
  const editorInstance = editor.value
  if (!editorInstance) {
    return
  }
  if (type === 'bulletList') {
    editorInstance.chain().focus().toggleBulletList().run()
  } else {
    editorInstance.chain().focus().toggleOrderedList().run()
  }
}

async function toggleLink() {
  const editorInstance = editor.value
  if (!editorInstance) {
    return
  }
  const previousUrl = editorInstance.getAttributes('link').href as string | undefined
  if (previousUrl) {
    editorInstance.chain().focus().extendMarkRange('link').unsetLink().run()
    return
  }
  try {
    const { value } = await ElMessageBox.prompt('请输入链接地址', '插入链接', {
      inputValue: 'https://',
      confirmButtonText: '确定',
      cancelButtonText: '取消'
    })
    editorInstance.chain().focus().extendMarkRange('link').setLink({ href: value }).run()
  } catch {
    // 用户取消
  }
}

function insertTable() {
  editor.value?.chain().focus().insertTable({ rows: 2, cols: 2, withHeaderRow: true }).run()
}

function openImageDialog() {
  embedDialogMode.value = 'image'
  embedDialogVisible.value = true
}

function openFileDialog() {
  embedDialogMode.value = 'file'
  embedDialogVisible.value = true
}

function handleEmbedInsert(payload: { fileId: string; originalName: string; fileType: string }) {
  void insertEmbed(payload.fileId, payload.originalName, payload.fileType)
}

async function insertEmbed(fileId: string, originalName: string, fileType: string) {
  const currentDocument = documentContent.value
  if (!currentDocument) {
    return
  }
  const tokenUrl = await getEmbedToken(fileId)
  const streamUrl = tokenUrl ?? `/api/files/${fileId}/stream`
  const editorInstance = editor.value
  if (!editorInstance) {
    return
  }
  if (fileType === 'image') {
    editorInstance.chain().focus().setImage({ src: streamUrl, alt: originalName }).run()
  } else {
    editorInstance.chain().focus().insertContent(`<a href="${streamUrl}">${escapeHtml(originalName)}</a>`).run()
  }
  editorVersion.value += 1
  void nextTick(applyEditorOutlineIds)
}

function imageFilesFrom(data: DataTransfer | null): File[] {
  if (!data) {
    return []
  }
  const files: File[] = []
  if (data.files) {
    files.push(...Array.from(data.files).filter((file) => file.type.startsWith('image/')))
  }
  if (data.items) {
    for (const item of Array.from(data.items)) {
      if (item.kind === 'file') {
        const file = item.getAsFile()
        if (file && file.type.startsWith('image/')) {
          files.push(file)
        }
      }
    }
  }
  return files
}

function handlePasteImages(_view: EditorView, event: ClipboardEvent, _slice: Slice): boolean {
  const files = imageFilesFrom(event.clipboardData)
  if (files.length === 0) {
    return false
  }
  void insertUploadedImages(files)
  return true
}

function handleDropImages(view: EditorView, event: DragEvent, _slice: Slice, moved: boolean): boolean {
  if (moved) {
    return false
  }
  const files = imageFilesFrom(event.dataTransfer)
  if (files.length === 0) {
    return false
  }
  event.preventDefault()
  const coordinates = view.posAtCoords({ left: event.clientX, top: event.clientY })
  if (coordinates) {
    view.dispatch(view.state.tr.setSelection(new TextSelection(view.state.doc.resolve(coordinates.pos))))
    view.focus()
  }
  void insertUploadedImages(files)
  return true
}

async function insertUploadedImages(files: File[]) {
  const currentDocument = documentContent.value
  if (!currentDocument || currentDocument.document_format === 'plain_text') {
    return
  }
  try {
    const attachmentPathId = await ensureAttachmentFolder(fromPathId.value ?? 'root')
    for (const file of files) {
      const uploaded = await filesApi.uploadFile({
        file,
        pathId: attachmentPathId,
        documentAttachment: true,
        attachmentDocumentId: currentDocument.file_id,
        encryptionEnabled: true,
        conflictStrategy: 'rename'
      })
      insertEmbed(uploaded.file_id, uploaded.original_name, uploaded.file_type)
    }
    ElMessage.success(`已插入 ${files.length} 张图片`)
  } catch (error) {
    const message = error instanceof Error ? error.message : '图片上传失败'
    ElMessage.error(message)
  }
}

function findEventImage(event: MouseEvent): HTMLImageElement | null {
  return event.target instanceof Element ? event.target.closest('img') : null
}

function imageSource(image: HTMLImageElement): string {
  return image.currentSrc || image.src || image.getAttribute('src') || ''
}

async function openDocumentImagePreview(event: MouseEvent) {
  const image = findEventImage(event)
  if (!image) {
    return
  }
  const fileId = extractDocumentImageFileId(imageSource(image))
  if (!fileId) {
    ElMessage.warning('只能预览文档内引用的知识库图片')
    return
  }

  imagePreviewTitle.value = image.alt || image.getAttribute('title') || '图片预览'
  imagePreviewVisible.value = true
  imagePreviewLoading.value = true
  revokeImagePreviewUrl()
  try {
    const blob = await filesApi.getPreviewBlob(fileId)
    imagePreviewUrl.value = URL.createObjectURL(blob)
  } catch (error) {
    imagePreviewVisible.value = false
    const message = error instanceof Error ? error.message : '图片预览加载失败'
    ElMessage.error(message)
  } finally {
    imagePreviewLoading.value = false
  }
}

function handleImagePreviewVisibleChange(visible: boolean) {
  imagePreviewVisible.value = visible
  if (!visible) {
    revokeImagePreviewUrl()
  }
}

function revokeImagePreviewUrl() {
  if (imagePreviewUrl.value) {
    URL.revokeObjectURL(imagePreviewUrl.value)
    imagePreviewUrl.value = ''
  }
}

function disconnectRenderedEmbedObserver() {
  renderedEmbedObserver?.disconnect()
  renderedEmbedObserver = null
}

function observeRenderedEmbeds() {
  disconnectRenderedEmbedObserver()
  if (mode.value !== 'read') {
    return
  }

  const container = canvasRef.value
  if (!container) {
    return
  }

  const elements = Array.from(
    container.querySelectorAll<HTMLImageElement | HTMLAnchorElement>(
      'img[src*="/api/files/"][src*="/stream"], a[href*="/api/files/"][href*="/stream"]'
    )
  )
  if (elements.length === 0) {
    return
  }

  if (typeof IntersectionObserver === 'undefined') {
    elements.forEach((element) => {
      void resolveRenderedEmbed(element)
    })
    return
  }

  renderedEmbedObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) {
          continue
        }
        const element = entry.target as HTMLImageElement | HTMLAnchorElement
        renderedEmbedObserver?.unobserve(element)
        void resolveRenderedEmbed(element)
      }
    },
    {
      root: container,
      rootMargin: '520px 0px'
    }
  )
  elements.forEach((element) => renderedEmbedObserver?.observe(element))
}

async function resolveRenderedEmbed(element: HTMLImageElement | HTMLAnchorElement) {
  const attribute = element instanceof HTMLImageElement ? 'src' : 'href'
  const originalUrl = element.getAttribute(attribute)
  const fileId = extractDocumentImageFileId(originalUrl)
  if (!originalUrl || !fileId || element.dataset.embedResolving === 'true') {
    return
  }

  element.dataset.embedResolving = 'true'
  try {
    const tokenUrl = await getEmbedToken(fileId)
    if (tokenUrl && element.getAttribute(attribute) === originalUrl) {
      element.setAttribute(attribute, tokenUrl)
    }
  } finally {
    delete element.dataset.embedResolving
  }
}

watch(
  [fileId, () => settingsStore.showHiddenContent],
  () => {
    void loadDocument()
  },
  { immediate: true }
)

watch(outlineItems, (items) => {
  activeOutlineId.value = items[0]?.id ?? ''
  void nextTick(() => {
    applyEditorOutlineIds()
    updateActiveOutline()
  })
})

watch(sourceContent, () => {
  if (readSectionIndex.value >= readSections.value.length) {
    readSectionIndex.value = 0
  }
  if (mode.value === 'source') {
    void nextTick(resizeSourceTextarea)
  }
})

onBeforeUnmount(() => {
  disconnectRenderedEmbedObserver()
  editor.value?.destroy()
  revokeImagePreviewUrl()
})
</script>

<template>
  <section class="page-shell document-view">
    <div class="page-heading">
      <div>
        <h1>{{ documentContent?.original_name || '文档' }}</h1>
        <p>{{ documentFormatText }} · {{ documentContent?.size_bytes ?? 0 }} B</p>
      </div>
      <div class="document-view__actions">
        <el-button :icon="ArrowLeft" @click="backToFolder">返回列表</el-button>
        <el-button :icon="Refresh" :loading="loading" @click="loadDocument()">刷新</el-button>
        <el-button :icon="Download" :loading="exporting" :disabled="!documentContent" @click="exportDocument">导出</el-button>
        <el-button v-if="mode !== 'read'" :icon="Switch" :disabled="!documentContent" @click="openConvertDialog">转换</el-button>
        <el-button v-if="mode !== 'read'" :icon="MagicStick" :disabled="!documentContent" @click="beautifyDocument">整理文本</el-button>
        <el-button v-if="mode !== 'read'" type="primary" :icon="UploadFilled" :loading="saving" :disabled="!documentContent" @click="saveDocument">
          保存
        </el-button>
      </div>
    </div>

    <section class="work-panel">
      <div class="panel-header document-view__header">
        <div class="document-view__mode-row">
          <el-radio-group :model-value="mode" size="small" @change="handleModeChange">
            <el-radio-button label="read">阅读</el-radio-button>
            <el-radio-button label="edit">编辑</el-radio-button>
            <el-radio-button label="source">源码</el-radio-button>
          </el-radio-group>
          <span class="muted document-view__mode-label">{{ mode === 'read' ? '专注阅读 · 分章节渲染' : '创作与整理' }}</span>
          <el-button
            v-if="mode === 'read'"
            type="primary"
            size="small"
            :disabled="!documentContent"
            @click="setMode('edit')"
          >
            编辑文档
          </el-button>
          <el-button
            v-if="mode === 'read'"
            size="small"
            text
            :icon="Refresh"
            :loading="sectionLoading"
            title="按当前规则重新识别章节"
            @click="loadDocument(0)"
          >
            {{ readDetectionText }}
          </el-button>
          <el-button
            v-else-if="mode === 'edit' && !showAiAssistant"
            size="small"
            :icon="MagicStick"
            @click="openAiAssistant"
          >
            AI 助手
          </el-button>
          <el-button v-if="showOutline" class="document-view__outline-button" size="small" @click="outlineDrawerVisible = true">
            目录
          </el-button>
        </div>
        <div v-if="mode === 'read'" class="document-view__reading-row">
          <div class="document-view__read-font-controls">
          <el-button size="small" title="减小阅读字号" :disabled="readFontSize <= MIN_READ_FONT_SIZE" @click="decreaseReadFontSize">
            A−
          </el-button>
          <span class="document-view__read-font-size">{{ readFontSize }}px</span>
          <el-button size="small" title="增大阅读字号" :disabled="readFontSize >= MAX_READ_FONT_SIZE" @click="increaseReadFontSize">
            A+
          </el-button>
          </div>
          <div v-if="readSections.length > 1" class="document-view__read-section-controls">
          <el-button size="small" :loading="sectionLoading" :disabled="readSectionIndex === 0 || sectionLoading" @click="selectReadSection(readSectionIndex - 1)">上一节</el-button>
          <el-select
            :model-value="readSectionIndex"
            size="small"
            class="document-view__read-section-select"
            aria-label="阅读章节"
            :disabled="sectionLoading"
            @update:model-value="selectReadSection(Number($event))"
          >
            <el-option
              v-for="(section, index) in readSections"
              :key="`${section.sourceLine}-${index}`"
              :label="`${index + 1}. ${section.title}`"
              :value="index"
            />
          </el-select>
          <span class="document-view__read-section-label">{{ readSectionLabel }}</span>
          <el-button size="small" :loading="sectionLoading" :disabled="readSectionIndex >= readSections.length - 1 || sectionLoading" @click="selectReadSection(readSectionIndex + 1)">下一节</el-button>
          </div>
        </div>
      </div>
      <div v-loading="loading" class="panel-body document-view__body">
        <el-alert
          v-if="largeDocumentHint"
          class="document-view__large-hint"
          type="info"
          show-icon
          :closable="false"
          :title="largeDocumentHint"
        />
        <div v-if="showToolbar" class="document-view__toolbar">
          <el-select v-model="headingLevel" size="small" class="document-view__toolbar-heading" placeholder="标题">
            <el-option label="正文" :value="0" />
            <el-option v-for="level in [1, 2, 3, 4]" :key="level" :label="`标题 ${level}`" :value="level" />
          </el-select>

          <span class="document-view__toolbar-sep" />

          <el-button-group>
            <el-button
              size="small"
              :type="toolbarActive.bold ? 'primary' : 'default'"
              title="加粗"
              @click="toggleMark('bold')"
            >
              <b>B</b>
            </el-button>
          </el-button-group>

          <el-button-group class="document-view__toolbar-extended">
            <el-button
              size="small"
              :type="toolbarActive.italic ? 'primary' : 'default'"
              title="斜体"
              @click="toggleMark('italic')"
            >
              <i>I</i>
            </el-button>
            <el-button
              size="small"
              :type="toolbarActive.strike ? 'primary' : 'default'"
              title="删除线"
              @click="toggleMark('strike')"
            >
              <s>S</s>
            </el-button>
            <el-button
              size="small"
              :type="toolbarActive.code ? 'primary' : 'default'"
              title="行内代码"
              @click="toggleMark('code')"
            >
              <code>&lt;/&gt;</code>
            </el-button>
          </el-button-group>

          <span class="document-view__toolbar-sep document-view__toolbar-extended" />

          <el-button-group>
            <el-button
              size="small"
              :type="toolbarActive.bulletList ? 'primary' : 'default'"
              title="无序列表"
              :icon="List"
              @click="toggleList('bulletList')"
            />
            <el-button
              size="small"
              :type="toolbarActive.orderedList ? 'primary' : 'default'"
              title="有序列表"
              @click="toggleList('orderedList')"
            >
              1.
            </el-button>
          </el-button-group>

          <span class="document-view__toolbar-sep document-view__toolbar-extended" />

          <el-button-group class="document-view__toolbar-extended">
            <el-button
              size="small"
              :type="toolbarActive.blockquote ? 'primary' : 'default'"
              title="引用"
              @click="editor?.chain().focus().toggleBlockquote().run()"
            >
              ❝
            </el-button>
            <el-button
              size="small"
              :type="toolbarActive.codeBlock ? 'primary' : 'default'"
              title="代码块"
              @click="editor?.chain().focus().toggleCodeBlock().run()"
            >
              &lt;/&gt;
            </el-button>
            <el-button
              size="small"
              :type="toolbarActive.link ? 'primary' : 'default'"
              title="链接"
              :icon="LinkIcon"
              @click="toggleLink"
            />
            <el-button size="small" title="分割线" @click="editor?.chain().focus().setHorizontalRule().run()">—</el-button>
          </el-button-group>

          <span class="document-view__toolbar-sep document-view__toolbar-extended" />

          <el-button-group class="document-view__toolbar-extended">
            <el-button size="small" title="插入表格" :icon="Grid" @click="insertTable" />
            <template v-if="toolbarActive.table">
              <el-button size="small" title="上方插入行" :icon="Plus" @click="editor?.chain().focus().addRowBefore().run()" />
              <el-button size="small" title="下方插入行" :icon="Plus" @click="editor?.chain().focus().addRowAfter().run()" />
              <el-button size="small" title="左侧插入列" :icon="Plus" @click="editor?.chain().focus().addColumnBefore().run()" />
              <el-button size="small" title="右侧插入列" :icon="Plus" @click="editor?.chain().focus().addColumnAfter().run()" />
              <el-button size="small" title="删除当前行" :icon="Minus" @click="editor?.chain().focus().deleteRow().run()" />
              <el-button size="small" title="删除当前列" :icon="Minus" @click="editor?.chain().focus().deleteColumn().run()" />
              <el-button size="small" title="删除表格" :icon="Remove" @click="editor?.chain().focus().deleteTable().run()" />
            </template>
          </el-button-group>

          <el-dropdown class="document-view__toolbar-more" trigger="click">
            <el-button size="small" :icon="MoreFilled" aria-label="更多编辑工具" />
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item @click="toggleMark('italic')"><i>I</i> 斜体</el-dropdown-item>
                <el-dropdown-item @click="toggleMark('strike')"><s>S</s> 删除线</el-dropdown-item>
                <el-dropdown-item @click="toggleMark('code')">行内代码</el-dropdown-item>
                <el-dropdown-item divided @click="editor?.chain().focus().toggleBlockquote().run()">引用</el-dropdown-item>
                <el-dropdown-item @click="editor?.chain().focus().toggleCodeBlock().run()">代码块</el-dropdown-item>
                <el-dropdown-item @click="toggleLink">链接</el-dropdown-item>
                <el-dropdown-item @click="editor?.chain().focus().setHorizontalRule().run()">分割线</el-dropdown-item>
                <el-dropdown-item divided :icon="Grid" @click="insertTable">插入表格</el-dropdown-item>
                <template v-if="toolbarActive.table">
                  <el-dropdown-item @click="editor?.chain().focus().addRowBefore().run()">上方插入行</el-dropdown-item>
                  <el-dropdown-item @click="editor?.chain().focus().addRowAfter().run()">下方插入行</el-dropdown-item>
                  <el-dropdown-item @click="editor?.chain().focus().addColumnBefore().run()">左侧插入列</el-dropdown-item>
                  <el-dropdown-item @click="editor?.chain().focus().addColumnAfter().run()">右侧插入列</el-dropdown-item>
                  <el-dropdown-item @click="editor?.chain().focus().deleteRow().run()">删除当前行</el-dropdown-item>
                  <el-dropdown-item @click="editor?.chain().focus().deleteColumn().run()">删除当前列</el-dropdown-item>
                  <el-dropdown-item divided @click="editor?.chain().focus().deleteTable().run()">删除表格</el-dropdown-item>
                </template>
              </el-dropdown-menu>
            </template>
          </el-dropdown>

          <span class="document-view__toolbar-sep" />

          <el-button-group>
            <el-button size="small" title="插入图片" :icon="Picture" @click="openImageDialog" />
            <el-button size="small" title="插入附件" :icon="Paperclip" @click="openFileDialog" />
          </el-button-group>

          <span class="document-view__toolbar-sep" />

          <el-button-group>
            <el-button size="small" title="撤销" :icon="RefreshLeft" @click="editor?.chain().focus().undo().run()" />
            <el-button size="small" title="重做" :icon="RefreshRight" @click="editor?.chain().focus().redo().run()" />
          </el-button-group>
        </div>

        <div
          v-if="documentContent"
          class="document-view__workspace"
          :class="{
            'document-view__workspace--with-outline': showOutline,
            'document-view__workspace--with-ai': showAiAssistant
          }"
        >
          <DocumentOutline
            v-if="showOutline"
            class="document-view__desktop-outline"
            :items="outlineItems"
            :active-id="activeOutlineId"
            @navigate="scrollToOutline"
          />
          <div
            ref="canvasRef"
            v-loading="editorLoading"
            element-loading-text="正在准备编辑器"
            class="document-view__canvas"
            :class="`document-view__canvas--${mode}`"
            @scroll="updateActiveOutline"
            @dblclick="openDocumentImagePreview"
            @mouseup="updateSelectedText"
            @keyup="updateSelectedText"
          >
            <div v-if="mode === 'read'" class="document-view__reading-content">
              <article
                class="document-view__rendered document-view__prose"
                :style="{ '--document-read-font-size': `${readFontSize}px` }"
                v-html="safeRenderedHtml"
              />
              <nav v-if="readSections.length > 1" class="document-view__chapter-footer" aria-label="章节导航">
                <el-button size="small" :loading="sectionLoading" :disabled="readSectionIndex === 0 || sectionLoading" @click="selectReadSection(readSectionIndex - 1)">
                  上一节
                </el-button>
                <el-select
                  :model-value="readSectionIndex"
                  size="small"
                  class="document-view__chapter-footer-select"
                  aria-label="跳转章节"
                  :disabled="sectionLoading"
                  @update:model-value="selectReadSection(Number($event))"
                >
                  <el-option
                    v-for="(section, index) in readSections"
                    :key="`${section.sourceLine}-${index}`"
                    :label="`${index + 1}. ${section.title}`"
                    :value="index"
                  />
                </el-select>
                <span class="document-view__chapter-footer-status">{{ readSectionIndex + 1 }} / {{ readSections.length }}</span>
                <el-button size="small" :loading="sectionLoading" :disabled="readSectionIndex >= readSections.length - 1 || sectionLoading" @click="selectReadSection(readSectionIndex + 1)">
                  下一节
                </el-button>
              </nav>
            </div>
            <EditorContent v-else-if="mode === 'edit'" class="document-view__editor" :editor="editor" />
            <textarea
              v-else
              ref="sourceRef"
              v-model="sourceContent"
              class="document-view__source"
              @input="resizeSourceTextarea"
              @scroll="updateActiveOutline"
            />
          </div>
          <aside v-if="showAiAssistant" class="document-view__ai-workspace">
            <div class="document-view__ai-heading">
              <span>AI 创作工作区</span>
              <el-button size="small" text @click="closeAiAssistant">收起</el-button>
            </div>
            <AiAssistantPanel
              :document="documentContent"
              :selected-text="selectedText"
              :hidden="Boolean(documentContent?.is_hidden)"
              @summary-written="handleSummaryWritten"
            />
          </aside>
        </div>
        <el-empty v-else description="暂无文档内容" />
      </div>
    </section>

    <el-drawer v-model="outlineDrawerVisible" title="文档目录" direction="btt" size="min(64vh, 420px)">
      <DocumentOutline
        :items="outlineItems"
        :active-id="activeOutlineId"
        @navigate="navigateOutline"
      />
    </el-drawer>

    <el-dialog v-model="convertVisible" title="转换为新文件" width="420px">
      <el-form label-position="top">
        <el-form-item label="目标格式">
          <el-select v-model="convertForm.target_format">
            <el-option label="纯文本" value="plain_text" />
            <el-option label="Markdown" value="markdown" />
            <el-option label="HTML" value="html" />
          </el-select>
        </el-form-item>
        <el-form-item label="目标文件名">
          <el-input v-model="convertForm.target_name" placeholder="留空则使用原文件名" maxlength="512" show-word-limit />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="convertVisible = false">取消</el-button>
        <el-button type="primary" :loading="converting" @click="convertDocument">生成新文件</el-button>
      </template>
    </el-dialog>

    <DocumentEmbedDialog
      v-model="embedDialogVisible"
      :mode="embedDialogMode"
      :document-id="documentContent?.file_id"
      :parent-path-id="fromPathId ?? 'root'"
      @insert="handleEmbedInsert"
    />

    <DocumentImagePreview
      :model-value="imagePreviewVisible"
      :title="imagePreviewTitle"
      :image-url="imagePreviewUrl"
      :loading="imagePreviewLoading"
      @update:model-value="handleImagePreviewVisibleChange"
    />
  </section>
</template>

<style scoped>
.document-view {
  display: grid;
  gap: 16px;
  container-type: inline-size;
}

.document-view__actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}

.document-view__outline-button,
.document-view__toolbar-more {
  display: none;
}

.document-view__header {
  display: grid;
  align-items: center;
  justify-content: stretch;
  gap: 10px;
}

.document-view__mode-row,
.document-view__reading-row {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 10px;
}

.document-view__reading-row {
  justify-content: space-between;
}

.document-view__body {
  display: flex;
  flex-direction: column;
  min-height: 68vh;
}

.document-view__large-hint {
  margin-bottom: 12px;
}

.document-view__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 8px 10px;
  margin-bottom: 12px;
  background: #fff;
  border: 1px solid var(--pfmt-border);
  border-radius: 8px;
}

.document-view__toolbar-heading {
  width: 104px;
}

.document-view__toolbar-sep {
  width: 1px;
  height: 20px;
  background: var(--pfmt-border);
  margin: 0 2px;
}

.document-view__read-font-controls {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
}

.document-view__read-section-controls {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 6px;
}

.document-view__read-section-select {
  width: min(220px, 30vw);
}

.document-view__read-section-label {
  max-width: 180px;
  overflow: hidden;
  color: var(--pfmt-text-secondary);
  font-size: 13px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.document-view__read-font-size {
  min-width: 38px;
  color: var(--pfmt-text-secondary);
  font-size: 13px;
  text-align: center;
}

.document-view__workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
  align-items: start;
}

.document-view__workspace--with-outline {
  grid-template-columns: minmax(180px, 220px) minmax(0, 1fr);
}

.document-view__workspace--with-ai {
  grid-template-columns: minmax(180px, 220px) minmax(0, 1fr) minmax(280px, 320px);
}

.document-view__ai-workspace {
  position: sticky;
  top: 16px;
  min-width: 0;
}

.document-view__ai-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 2px 8px;
  color: var(--pfmt-text-secondary);
  font-size: 13px;
  font-weight: 600;
}

.document-view__canvas {
  flex: 1;
  min-height: 62vh;
  overflow: auto;
  padding: 22px 24px;
  background: #fff;
  border: 1px solid var(--pfmt-border);
  border-radius: 8px;
  color: var(--pfmt-text);
  line-height: 1.72;
}

.document-view__canvas--read {
  padding: 34px clamp(24px, 6vw, 96px);
  background: #f5f7fb;
}

.document-view__canvas--source {
  padding: 0;
  background: #fbfcfe;
}

.document-view__rendered,
.document-view__editor,
.document-view__source {
  min-height: calc(62vh - 36px);
}

.document-view__reading-content {
  display: grid;
  gap: 18px;
  scroll-margin-top: calc(var(--pfmt-topbar-height) + 16px);
}

.document-view__chapter-footer {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  max-width: 760px;
  margin: 0 auto;
  padding: 12px;
  background: rgb(255 255 255 / 78%);
  border: 1px solid #e0e7f0;
  border-radius: 10px;
}

.document-view__chapter-footer-select {
  width: min(280px, 36vw);
}

.document-view__chapter-footer-status {
  min-width: 48px;
  color: var(--pfmt-text-secondary);
  font-size: 13px;
  text-align: center;
}

.document-view__prose,
.document-view__editor :deep(.ProseMirror) {
  max-width: 880px;
  min-height: calc(62vh - 44px);
  margin: 0 auto;
  color: var(--pfmt-text);
  line-height: 1.72;
}

.document-view__canvas--read .document-view__prose {
  max-width: 760px;
  min-height: calc(62vh - 68px);
  padding: clamp(28px, 5vw, 56px);
  background: #fff;
  border: 1px solid #e9edf4;
  border-radius: 12px;
  box-shadow: 0 10px 32px rgb(15 23 42 / 6%);
}

@container (max-width: 1040px) {
  .document-view__workspace--with-outline,
  .document-view__workspace--with-ai {
    grid-template-columns: minmax(0, 1fr);
  }

  .document-view__desktop-outline {
    display: none;
  }

  .document-view__outline-button {
    display: inline-flex;
  }

  .document-view__read-section-label {
    display: none;
  }
}

@container (max-width: 720px) {
  .document-view__mode-label {
    display: none;
  }

  .document-view__header {
    align-items: stretch;
  }

  .document-view__mode-row,
  .document-view__reading-row {
    flex-wrap: wrap;
  }

  .document-view__reading-row {
    align-items: stretch;
  }

  .document-view__read-section-controls {
    flex: 1 1 100%;
  }

  .document-view__read-section-select {
    flex: 1;
    width: auto;
  }
}

.document-view__prose {
  font-size: var(--document-read-font-size);
}

.document-view__editor :deep(.ProseMirror) {
  font-size: 15px;
}

.document-view__editor :deep(.ProseMirror) {
  outline: none;
}

.document-view__prose :deep(*) {
  overflow-wrap: break-word;
}

.document-view__prose :deep(p),
.document-view__editor :deep(.ProseMirror p) {
  margin: 0.72em 0;
}

.document-view__prose :deep(h1),
.document-view__prose :deep(h2),
.document-view__prose :deep(h3),
.document-view__prose :deep(h4),
.document-view__prose :deep(h5),
.document-view__prose :deep(h6),
.document-view__editor :deep(h1),
.document-view__editor :deep(h2),
.document-view__editor :deep(h3),
.document-view__editor :deep(h4),
.document-view__editor :deep(h5),
.document-view__editor :deep(h6) {
  scroll-margin-top: 16px;
  margin: 1.35em 0 0.55em;
  color: #172033;
  font-weight: 700;
  line-height: 1.32;
}

.document-view__prose :deep(h1),
.document-view__editor :deep(h1) {
  padding-bottom: 0.28em;
  border-bottom: 1px solid #d9e1ec;
  font-size: 1.85em;
}

.document-view__prose :deep(h2),
.document-view__editor :deep(h2) {
  padding-bottom: 0.22em;
  border-bottom: 1px solid #edf1f6;
  font-size: 1.45em;
}

.document-view__prose :deep(h3),
.document-view__editor :deep(h3) {
  font-size: 1.22em;
}

.document-view__prose :deep(h4),
.document-view__editor :deep(h4) {
  font-size: 1.08em;
}

.document-view__prose :deep(a),
.document-view__editor :deep(a) {
  color: var(--el-color-primary);
  text-decoration: none;
  border-bottom: 1px solid color-mix(in srgb, var(--el-color-primary) 38%, transparent);
}

.document-view__prose :deep(a:hover),
.document-view__editor :deep(a:hover) {
  border-bottom-color: var(--el-color-primary);
}

.document-view__prose :deep(ul),
.document-view__prose :deep(ol),
.document-view__editor :deep(ul),
.document-view__editor :deep(ol) {
  margin: 0.72em 0;
  padding-left: 1.55em;
}

.document-view__prose :deep(li + li),
.document-view__editor :deep(li + li) {
  margin-top: 0.24em;
}

.document-view__prose :deep(blockquote),
.document-view__editor :deep(blockquote) {
  margin: 1em 0;
  padding: 10px 14px 10px 16px;
  color: #44536a;
  background: #f6f8fb;
  border: 1px solid #dce5f0;
  border-left: 4px solid #6f95bd;
  border-radius: 6px;
}

.document-view__prose :deep(blockquote > :first-child),
.document-view__editor :deep(blockquote > :first-child) {
  margin-top: 0;
}

.document-view__prose :deep(blockquote > :last-child),
.document-view__editor :deep(blockquote > :last-child) {
  margin-bottom: 0;
}

.document-view__prose :deep(code),
.document-view__editor :deep(code) {
  padding: 0.12em 0.36em;
  color: #9b2c2c;
  background: #fff1f0;
  border: 1px solid #ffd4ce;
  border-radius: 4px;
  font-family: ui-monospace, SFMono-Regular, Consolas, 'Liberation Mono', monospace;
  font-size: 0.92em;
}

.document-view__prose :deep(pre),
.document-view__editor :deep(pre) {
  margin: 1em 0;
  padding: 14px 16px;
  overflow-x: auto;
  color: #d9e3f0;
  background: #182230;
  border: 1px solid #2c3a4d;
  border-radius: 8px;
  line-height: 1.65;
}

.document-view__prose :deep(pre code),
.document-view__editor :deep(pre code) {
  display: block;
  padding: 0;
  color: inherit;
  background: transparent;
  border: 0;
  border-radius: 0;
  font-size: 13px;
  white-space: pre;
}

.document-view__prose :deep(hr),
.document-view__editor :deep(hr) {
  margin: 1.5em 0;
  border: 0;
  border-top: 1px solid #d7deea;
}

.document-view__prose :deep(img),
.document-view__editor :deep(img) {
  display: block;
  max-width: 100%;
  height: auto;
  margin: 1em auto;
  border: 1px solid #dce5f0;
  border-radius: 8px;
  cursor: zoom-in;
}

.document-view__editor :deep(.ProseMirror-selectednode) {
  outline: 2px solid var(--el-color-primary);
  outline-offset: 2px;
}

.document-view__prose :deep(table),
.document-view__editor :deep(table) {
  width: 100%;
  margin: 1em 0;
  border-collapse: collapse;
  font-size: 14px;
}

.document-view__prose :deep(th),
.document-view__prose :deep(td),
.document-view__editor :deep(th),
.document-view__editor :deep(td) {
  border: 1px solid #d7deea;
  padding: 8px 10px;
  vertical-align: top;
}

.document-view__prose :deep(th),
.document-view__editor :deep(th) {
  color: #263449;
  background: #f3f6fa;
  font-weight: 700;
}

.document-view__source {
  width: 100%;
  height: calc(62vh - 36px);
  min-height: calc(62vh - 36px);
  padding: 22px 24px;
  overflow: auto;
  resize: none;
  border: 0;
  outline: none;
  color: #1e293b;
  background: transparent;
  font-family: ui-monospace, SFMono-Regular, Consolas, 'Liberation Mono', monospace;
  font-size: 14px;
  line-height: 1.72;
  tab-size: 2;
}

.document-view__canvas:focus-within {
  border-color: var(--el-color-primary);
}

@media (max-width: 820px) {
  .document-view__actions {
    justify-content: flex-start;
    margin-top: 12px;
  }

  .document-view__read-font-controls {
    margin-left: 0;
  }

  .document-view__toolbar {
    gap: 5px;
    padding: 8px;
  }

  .document-view__toolbar-extended,
  .document-view__desktop-outline {
    display: none;
  }

  .document-view__toolbar-more {
    display: inline-flex;
  }

  .document-view__canvas {
    min-height: 56vh;
    padding: 16px;
  }

  .document-view__canvas--read {
    padding: 14px 0;
    border-right: 0;
    border-left: 0;
    border-radius: 0;
  }

  .document-view__canvas--read .document-view__prose {
    min-height: calc(56vh - 28px);
    padding: 24px 20px;
    border-right: 0;
    border-left: 0;
    border-radius: 0;
    box-shadow: none;
  }

  .document-view__chapter-footer {
    width: 100%;
    padding: 10px;
    border-radius: 0;
    border-right: 0;
    border-left: 0;
  }

  .document-view__chapter-footer-select {
    flex: 1;
    width: auto;
  }

  .document-view__source {
    height: calc(56vh - 32px);
    min-height: calc(56vh - 32px);
    padding: 16px;
  }

  .document-view__rendered,
  .document-view__editor {
    min-height: calc(56vh - 32px);
  }

  .document-view__prose,
  .document-view__editor :deep(.ProseMirror) {
    min-height: calc(56vh - 32px);
  }

  .document-view__prose :deep(table),
  .document-view__editor :deep(table) {
    min-width: max-content;
  }
}

@media (max-width: 960px) {
  .document-view__workspace--with-outline,
  .document-view__workspace--with-ai {
    grid-template-columns: minmax(0, 1fr);
  }

  .document-view__desktop-outline,
  .document-view__ai-workspace {
    position: static;
    order: 2;
  }

  .document-view__canvas {
    max-height: none;
  }
}
</style>

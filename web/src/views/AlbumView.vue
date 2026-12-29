<script setup lang="ts">
import { computed, ref, watch, onBeforeUnmount, onMounted } from 'vue'
import { ArrowLeft, ArrowRight, Refresh, Search } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { exportOptions } from '@/utils/exportOptions'
import { saveBlobResponse } from '@/utils/download'
import { filesApi } from '@/api/files'
import type { AlbumChange, AlbumLibrary, AlbumItem } from '@/types/files'
import { useSettingsStore } from '@/stores/settingsStore'
import DocumentImagePreview from '@/components/DocumentImagePreview.vue'

import AlbumStorageDialog from '@/components/AlbumStorageDialog.vue'

const storageOpen = ref(false)
const hidden = ref(false)
const settings = useSettingsStore()
const library = ref<AlbumLibrary>({ images: [], documents: [] })
type Mode = 'images' | 'documents' | 'favorites' | 'custom'
type Card = AlbumItem & { images?: string[]; cover?: string }
const mode = ref<Mode>('images')
const custom = computed(() => (library.value.custom ?? []).map(item => ({ ...item, path_id: '' })))
const favorites = computed(() => new Set(library.value.favorites ?? []))
const collections = computed(() => mode.value === 'custom' ? custom.value : library.value.documents)
const checked = ref<string[]>([])
const exporting = ref(false)
async function downloadPhotos(single?: AlbumItem) {
  const doc = album.value
  const ids = single ? [single.id] : orderedSelection.value
  if (!ids.length && doc && mode.value === 'custom') ids.push(...doc.images)
  if (ids.length > 100) return ElMessage.warning('每次最多选择 100 张，请分批导出')
  exporting.value = true
  try {
    if (single) {
      saveBlobResponse(await filesApi.exportFile(single.id), single.name)
    } else if (ids.length) {
      saveBlobResponse(await filesApi.exportFiles(ids, 'images'), '图片.zip')
    } else if (doc) {
      const mode = await exportOptions([{ file_id: doc.id, original_name: doc.name }], true)
      if (mode) saveBlobResponse(await filesApi.exportFiles([doc.id], mode), doc.name + '.zip')
    }
  } finally {
    exporting.value = false
  }
}
const selected = ref('')
const query = ref('')
const loading = ref(false)
const failed = ref(false)
const page = ref(1)
const size = 20
const urls = ref<Record<string, string>>({})
const index = ref(-1)
const album = computed(() => collections.value.find(doc => doc.id === selected.value))
const imageMap = computed(() => new Map(library.value.images.map(item => [item.id, item])))
const covers = computed(() => ['documents', 'custom'].includes(mode.value) && !album.value)
const items = computed(() => {
  if (album.value) return album.value.images.map(id => imageMap.value.get(id)!)
  const rows = covers.value ? collections.value : mode.value === 'favorites'
    ? (library.value.favorites ?? []).map(id => imageMap.value.get(id)!).filter(Boolean) : library.value.images
  const search = query.value.trim().toLowerCase()
  return rows.filter(row => row.name.toLowerCase().includes(search))
})
const visible = computed(() => items.value.slice((page.value - 1) * size, page.value * size))
const current = computed(() => index.value < 0 ? undefined : items.value[index.value])
const sources = computed(() => {
  const result = new Map<string, AlbumItem[]>()
  for (const doc of library.value.documents) {
    for (const id of doc.images) {
      if (!result.has(id)) result.set(id, [])
      result.get(id)!.push(doc)
    }
  }
  return result
})
function documentLink(doc: AlbumItem) {
  return { name: 'document', params: { fileId: doc.id }, query: { pathId: doc.path_id } }
}
function imageId(item: Card) {
  return item.images ? item.cover || item.images[0] || '' : item.id
}
const orderedSelection = computed(() => items.value.filter(item => checked.value.includes(item.id)).map(item => item.id))
const busy = ref(false)
const picker = ref<HTMLInputElement>()
const progress = ref('')
async function upload(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (!files.length || busy.value) return
  if (files.length > 100 || files.some(file => !file.type.startsWith('image/'))) {
    return ElMessage.warning('请选择图片，每次最多 100 张')
  }
  const target = mode.value === 'custom' ? album.value : undefined
  const request = ++revision
  const ids: string[] = []
  busy.value = true
  try {
    for (const [i, file] of files.entries()) {
      progress.value = '上传中 ' + (i + 1) + '/' + files.length
      try {
        const saved = await filesApi.uploadFile({
          file, pathId: 'root', encryptionEnabled: settings.encryptionEnabled,
          isHidden: !!target?.is_hidden
        })
        ids.push(saved.file_id)
      } catch {
        // 单张失败后继续上传其余图片。
      }
      if (request !== revision) return
    }
    if (!ids.length) return ElMessage.error('没有图片上传成功')
    if (target) {
      try {
        const result = await filesApi.changeAlbum({ action: 'add', album_id: target.id, image_ids: ids })
        if (request !== revision) return
        library.value = result
        page.value = Math.max(1, Math.ceil(items.value.length / size))
      } catch {
        if (request !== revision) return
        ElMessage.warning('原图已保存到根目录，加入相册失败，请从全部图片重新加入')
        return await load()
      }
    } else {
      query.value = ''
      await load()
    }
    if (ids.length === files.length) ElMessage.success('已上传 ' + ids.length + ' 张图片')
    else ElMessage.warning('已上传 ' + ids.length + ' 张，失败 ' + (files.length - ids.length) + ' 张')
  } finally {
    progress.value = ''
    busy.value = false
  }
}
const dialog = ref<'create' | 'rename' | 'delete' | 'add' | 'remove' | ''>('')
const name = ref('')
const destination = ref('')
function begin(action: typeof dialog.value) {
  hidden.value = false
  dialog.value = action
  name.value = action === 'rename' ? album.value?.name || '' : ''
  destination.value = action === 'add' ? custom.value.find(row => row.id !== selected.value)?.id || '' : ''
}
function submit() {
  const action = dialog.value
  if (!action) return
  if (action === 'add' && destination.value) {
    return change({ action, album_id: destination.value, image_ids: orderedSelection.value })
  }
  if (action === 'remove') return change({ action, album_id: selected.value, image_ids: orderedSelection.value })
  if (action === 'delete') return change({ action, album_id: selected.value })
  if (!name.value.trim()) return ElMessage.warning('请输入相册名称')
  if (action === 'rename') return change({ action, name: name.value.trim(), album_id: selected.value })
  return change({ action: 'create', is_hidden: hidden.value, name: name.value.trim(), image_ids: orderedSelection.value })
}
async function change(payload: AlbumChange) {
  if (busy.value) return
  const request = ++revision
  busy.value = true
  try {
    const result = await filesApi.changeAlbum(payload)
    if (request !== revision) return
    dialog.value = ''
    const created = payload.action === 'create' && result.custom?.find(row =>
      row.name === payload.name && !custom.value.some(old => old.id === row.id))
    const previous = current.value?.id
    library.value = result
    if (!album.value) selected.value = ''
    index.value = previous ? items.value.findIndex(item => item.id === previous) : -1
    page.value = Math.min(page.value, Math.max(1, Math.ceil(items.value.length / size)))
    if (payload.action === 'create') {
      switchMode('custom')
      if (created) selected.value = created.id
      else if (!payload.is_hidden) {
        await load()
        return ElMessage.warning('未能确认新相册，请核对刷新后的列表')
      }
    }
    ElMessage.success(({ visibility: payload.is_hidden ? '已隐藏相册，开启显示隐藏内容后可查看' : '已取消隐藏',
      create: payload.is_hidden ? '已创建隐藏相册' : '已创建相册', rename: '已重命名', delete: '已删除相册，原图保留',
      add: '已加入相册', remove: '已从相册移除', favorite: '已收藏', unfavorite: '已取消收藏',
      cover: payload.image_ids?.length ? '已设置封面' : '已恢复自动封面' })[payload.action])
  } catch {
    // 请求层已显示失败原因，保留输入以便重试。
  } finally {
    busy.value = false
  }
}
function favorite(id: string) {
  return change({ action: favorites.value.has(id) ? 'unfavorite' : 'favorite', image_ids: [id] })
}
function cover(id?: string) {
  return change({ action: 'cover', album_id: selected.value, image_ids: id ? [id] : [] })
}
function switchMode(next: Mode) {
  mode.value = next
  selected.value = ''
  query.value = ''
  page.value = 1
  index.value = -1
}
function open(item: AlbumItem, offset: number) {
  if (covers.value) {
    selected.value = item.id
    page.value = 1
  } else index.value = (page.value - 1) * size + offset
}
function step(delta: number) {
  if (!current.value) return
  index.value = (index.value + delta + items.value.length) % items.value.length
  page.value = Math.floor(index.value / size) + 1
}
function keydown(event: KeyboardEvent) {
  if (!current.value) return
  if (event.key === 'Escape') index.value = -1
  if (event.key === 'ArrowLeft') step(-1)
  if (event.key === 'ArrowRight') step(1)
}

let revision = 0
async function load() {
  storageOpen.value = false
  const request = ++revision
  dialog.value = ''
  Object.values(urls.value).forEach(url => { if (url) URL.revokeObjectURL(url) })
  urls.value = {}
  index.value = -1
  library.value = { images: [], documents: [] }
  loading.value = true
  failed.value = false
  try {
    const result = await filesApi.albums()
    if (request !== revision) return
    library.value = result
    if (!album.value) selected.value = ''
    page.value = 1
  } catch {
    if (request === revision) failed.value = true
  } finally {
    if (request === revision) loading.value = false
  }
}
watch(() => [settings.showHiddenContent, settings.hiddenFeatureEnabled], load, { immediate: true, flush: 'sync' })
watch([mode, selected, query, library], () => { checked.value = [] })
watch(query, () => { page.value = 1 })
watch(visible, (rows, _, onCleanup) => {
  const cache: Record<string, string> = {}
  const ids = new Set(rows.map(imageId).filter(Boolean))
  for (const [id, url] of Object.entries(urls.value)) {
    if (url && ids.has(id)) cache[id] = url
    else if (url) URL.revokeObjectURL(url)
  }
  urls.value = cache
  let active = true
  onCleanup(() => {
    active = false
  })
  // 每页只加载封面或当前图片，切换会话、翻页或卸载后丢弃迟到的响应。
  const queue = [...ids].filter(id => !cache[id]).values()
  async function worker() {
    for (const id of queue) {
      if (!active) break
      try {
        const blob = await filesApi.getPreviewBlob(id)
        if (active) urls.value[id] = URL.createObjectURL(blob)
      } catch {
        if (active) urls.value[id] = ''
      }
    }
  }
  for (let i = 0; i < 4; i++) void worker()
})
onMounted(() => window.addEventListener('keydown', keydown))
onBeforeUnmount(() => {
  revision++
  Object.values(urls.value).forEach(url => { if (url) URL.revokeObjectURL(url) })
  window.removeEventListener('keydown', keydown)
})
</script>

<template>
  <section class="albums" :inert="!!progress">
    <header>
      <el-button v-if="album" :icon="ArrowLeft" circle aria-label="返回相册列表" @click="selected = ''; page = 1" />
      <h1>{{ album?.name ?? '相册' }}</h1>
      <RouterLink v-if="album && mode === 'documents'" :to="documentLink(album)">阅读原文</RouterLink>
      <input ref="picker" hidden type="file" multiple accept="image/*" @change="upload" />
      <el-button v-if="mode === 'images' || (mode === 'custom' && album)" type="primary"
        :disabled="busy || loading" @click="picker?.click()">{{ progress || '上传图片' }}</el-button>
      <el-button v-if="!album" :disabled="busy || loading" @click="begin('create')">新建相册</el-button>
      <el-button v-if="album?.images.length || checked.length" :loading="exporting" type="primary" @click="downloadPhotos()">
        {{ checked.length ? '导出所选图片 (' + checked.length + ')' : '导出相册' }}
      </el-button>
      <el-button v-if="!album" :disabled="loading || busy" aria-label="存储管理" @click="storageOpen = true">存储管理</el-button>
      <el-button :icon="Refresh" :loading="loading" circle aria-label="刷新相册" @click="load" />
    </header>
    <p v-if="album && mode === 'custom'">上传图片将自动加入本相册，原图保存在根目录{{ album.is_hidden ? '并设为隐藏' : '' }}。</p>
    <AlbumStorageDialog v-if="storageOpen" @close="storageOpen = false" @cleaned="load" />
    <nav v-if="!album">
      <button :class="{ active: mode === 'images' }" @click="switchMode('images')">全部图片 · {{ library.images.length }}</button>
      <button :class="{ active: mode === 'documents' }" @click="switchMode('documents')">文档相册 · {{ library.documents.length }}</button>
      <button :class="{ active: mode === 'favorites' }" @click="switchMode('favorites')">我的收藏 · {{ favorites.size }}</button>
      <button :class="{ active: mode === 'custom' }" @click="switchMode('custom')">自定义相册 · {{ custom.length }}</button>
      <el-input v-model="query" clearable :prefix-icon="Search" :placeholder="covers ? '搜索相册名' : '搜索图片名'" />
    </nav>
    <div v-else class="tools">
      <span>{{ items.length }} 张 · {{ mode === 'custom' ? '按加入顺序' : '按正文顺序 · 可见性跟随文档' }}{{ album.is_hidden ? ' · 已隐藏' : '' }}</span>
      <button v-if="album.cover" @click="cover()">恢复自动封面</button>
      <template v-if="mode === 'custom'">
        <button v-if="settings.hiddenFeatureEnabled || album.is_hidden" :disabled="busy"
          @click="change({ action: 'visibility', album_id: album.id, is_hidden: !album.is_hidden })">
          {{ album.is_hidden ? '取消隐藏' : '隐藏相册（原图可见性不变）' }}
        </button>
        <button @click="begin('rename')">重命名</button>
        <button class="danger" @click="begin('delete')">删除相册</button>
      </template>
    </div>
    <div v-if="checked.length" class="tools selected">
      <span>已选 {{ checked.length }} 张</span>
      <button @click="begin('add')">加入相册</button>
      <button @click="change({ action: mode === 'favorites' ? 'unfavorite' : 'favorite', image_ids: orderedSelection })">
        {{ mode === 'favorites' ? '取消收藏' : '收藏' }}
      </button>
      <button v-if="album && mode === 'custom'" @click="begin('remove')">移出相册</button>
      <button @click="checked = []">取消选择</button>
    </div>
    <el-empty v-if="failed" description="相册加载失败，请点击刷新重试" />
    <el-empty v-else-if="!loading && !items.length" :description="query && !album ? '没有匹配的结果' : mode === 'custom' ? (album ? '点击「上传图片」，或从全部图片选择加入' : '点击「新建相册」创建第一个相册') : mode === 'favorites' ? '点击图片上的星标即可收藏' : covers ? '暂无带本地配图的文档' : '暂无图片'" />
    <div v-else v-loading="loading" class="tiles">
      <article v-for="(item, offset) in visible" :key="item.id">
        <button class="tile" @click="open(item, offset)">
          <span class="photo">
            <span v-if="!imageId(item)">暂无图片</span>
            <img v-else-if="urls[imageId(item)]" :src="urls[imageId(item)]" :alt="item.name" />
            <span v-else>{{ urls[imageId(item)] === '' ? '预览失败' : '加载中…' }}</span>
            <b v-if="'images' in item">{{ (item.images as string[]).length }} 张</b>
          </span>
          <strong :title="item.name">{{ item.is_hidden ? '隐藏 · ' : '' }}{{ item.name }}</strong>
        </button>
        <button v-if="!covers" class="star" :aria-label="favorites.has(item.id) ? '取消收藏' : '收藏图片'"
          :aria-pressed="favorites.has(item.id)" :disabled="busy" @click="favorite(item.id)">{{ favorites.has(item.id) ? '★' : '☆' }}</button>
        <div v-if="!covers" class="photo-actions">
          <label><input v-model="checked" type="checkbox" :value="item.id" /> 选择</label>
          <button v-if="album" :disabled="busy || album.cover === item.id" @click="cover(item.id)">
            {{ album.cover === item.id ? '当前封面' : '设为封面' }}
          </button>
          <button :disabled="exporting" @click="downloadPhotos(item)">下载原图</button>
        </div>
        <RouterLink v-if="covers && mode === 'documents'" :to="documentLink(item)">阅读原文</RouterLink>
        <details v-else-if="!album && sources.has(item.id)">
          <summary>查看来源 · {{ sources.get(item.id)?.length }}</summary>
          <RouterLink v-for="doc in sources.get(item.id)" :key="doc.id" :to="documentLink(doc)">{{ doc.name }}</RouterLink>
        </details>
      </article>
    </div>
    <el-dialog v-if="dialog" :model-value="true" width="min(420px, 92vw)"
      :title="({ create: '新建相册', rename: '重命名相册', delete: '删除相册', add: '加入相册', remove: '移出相册' })[dialog]"
      @close="dialog = ''">
      <p v-if="dialog === 'delete'">删除「{{ album?.name }}」？只删除相册，不删除原图。</p>
      <p v-else-if="dialog === 'remove'">将所选 {{ checked.length }} 张图片移出当前相册？原图会保留。</p>
      <template v-else>
        <select v-if="dialog === 'add'" v-model="destination" aria-label="目标相册">
          <option value="">＋ 新建相册</option>
          <option v-for="row in custom.filter(a => a.id !== selected)" :key="row.id" :value="row.id">{{ row.name }}</option>
        </select>
        <el-input v-if="!destination" v-model="name" maxlength="80" placeholder="输入相册名称" @keyup.enter="submit" />
        <label v-if="settings.hiddenFeatureEnabled && !destination && dialog !== 'rename'">
          <input v-model="hidden" type="checkbox" /> 隐藏相册（原图可见性不变）
        </label>
      </template>
      <template #footer>
        <el-button @click="dialog = ''">取消</el-button>
        <el-button :type="dialog === 'delete' ? 'danger' : 'primary'" :loading="busy" @click="submit">确认</el-button>
      </template>
    </el-dialog>
    <el-pagination v-if="items.length > size" v-model:current-page="page" :page-size="size" :total="items.length" layout="prev, pager, next" :pager-count="5" />
    <DocumentImagePreview v-if="current" :key="current.id" :model-value="true"
      :title="(index + 1) + ' / ' + items.length + ' · ' + current.name"
      :image-url="urls[current.id] || ''" :loading="urls[current.id] === undefined" @update:model-value="index = -1">
      <button class="preview-star" :disabled="busy" @click="favorite(current.id)">
        {{ favorites.has(current.id) ? '★ 已收藏' : '☆ 收藏' }}
      </button>
      <div v-if="items.length > 1" class="controls">
        <el-button circle :icon="ArrowLeft" aria-label="上一张" @click="step(-1)" />
        <el-button circle :icon="ArrowRight" aria-label="下一张" @click="step(1)" />
      </div>
    </DocumentImagePreview>
  </section>
</template>

<style scoped>
article { position: relative; }
.star { position:absolute; right:8px; top:8px; width:40px; height:40px; border-radius:50%; background:#132132bb; color:white; font-size:24px; }
.preview-star { position:fixed; bottom:calc(20px + env(safe-area-inset-bottom)); left:50%; transform:translateX(-50%); min-height:44px; padding:0 22px; border-radius:24px; background:#132132dd; color:white; }
.star[aria-pressed=true] { color:#ffd166; }
.tools { display:flex; align-items:center; flex-wrap:wrap; gap:4px 16px; margin-bottom:14px; color:var(--pfmt-text-muted); font-size:14px; }
.tools button { min-height:40px; color:var(--pfmt-primary); }
.tools .danger { color:var(--el-color-danger); }
.selected { background:var(--pfmt-primary-soft); border-radius:10px; padding:4px 12px; }
select { width:100%; min-height:42px; padding:8px; margin-bottom:12px; border:1px solid var(--pfmt-border); border-radius:6px; background:var(--pfmt-surface); color:var(--pfmt-text); }
.photo-actions { flex-wrap:wrap; align-items:center; gap:2px 6px; }
.photo-actions label,.photo-actions button { min-height:36px; display:flex; align-items:center; }
.photo-actions button:disabled { color:var(--pfmt-text-muted); }
.photo-actions { display:flex; justify-content:space-between; margin:0 12px 12px; font-size:13px; color:var(--pfmt-primary); }
.albums { color: var(--pfmt-text); max-width: 1560px; margin: auto; padding: 12px; }
header, nav { display: flex; align-items: center; flex-wrap: wrap; gap: 16px; margin-bottom: 20px; }
h1 { flex: 1; font-size: 22px; margin: 0; overflow-wrap: anywhere; }
button:not(.el-button) { background: transparent; color: inherit; border: none; cursor: pointer; padding: 0; font: inherit; }
nav button { padding: 8px 0; border-bottom: 2px solid transparent; }
nav .active { color: var(--pfmt-primary); border-color: currentColor; font-weight: 600; }
nav .el-input { width: min(100%, 240px); margin-left: auto; }
.tiles { display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(min(190px, 100%), 1fr)); min-height: 120px; }
article { min-width: 0; background: var(--pfmt-surface); border: 1px solid var(--pfmt-border-soft); border-radius: 12px; overflow: hidden; }
.tile { width: 100%; text-align: left; }
.photo { display: grid; place-items: center; position: relative; aspect-ratio: 4/3; background: var(--pfmt-bg); color: var(--pfmt-text-muted); }
img { position: absolute; width: 100%; height: 100%; object-fit: cover; }
b { position: absolute; bottom: 8px; right: 8px; background: #000a; color: white; font-size: 12px; border-radius: 8px; padding: 4px 8px; }
strong { display: block; margin: 12px; white-space: nowrap; text-overflow: ellipsis; overflow: hidden; }
a, summary { color: var(--pfmt-primary); font-size: 13px; cursor: pointer; overflow-wrap: anywhere; }
article a, summary { display: block; margin: 0 12px 12px; }
summary { display: list-item; }
.el-pagination { margin-top: 24px; justify-content: center; }
.controls { position: fixed; top: 50%; left: 12px; right: 12px; display: flex; justify-content: space-between; pointer-events: none; }
.controls button { pointer-events: auto; }
@media (max-width: 560px) {
  .albums { padding: 0; }
  header { gap: 8px; }
  header h1 { flex-basis: 75%; }
  header .el-button { margin-left: 0; min-height: 40px; }
  .tiles { grid-template-columns: repeat(2,minmax(0,1fr)); gap: 8px; }
  nav { display:grid; grid-template-columns:1fr 1fr; gap:6px; }
  nav button { min-height:44px; font-size:14px; }
  nav .el-input { width: 100%; grid-column:1/-1; }
  .selected { position:sticky; top:var(--pfmt-topbar-height); z-index:2; gap:0 12px; }
  .star { width:44px; height:44px; }
  .photo-actions { margin:0 8px 8px; }
  .photo-actions label,.photo-actions button { min-height:42px; }
}
</style>

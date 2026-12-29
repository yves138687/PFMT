<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { filesApi } from '@/api/files'
import type { AlbumStorage } from '@/types/files'
import { formatFileSize as size } from '@/utils/format'
import DocumentImagePreview from './DocumentImagePreview.vue'

const emit = defineEmits(['close', 'cleaned'])
const report = ref<AlbumStorage>()
const busy = ref(false)
const duplicates = ref(false)
const selected = ref<string[]>([])
const confirm = ref(false)
const page = ref(1)
const preview = ref('')
const url = ref('')
const eligible = computed(() => new Set(report.value?.eligible))
const rows = computed(() => {
  const data = report.value
  if (!data) return []
  return duplicates.value
    ? data.duplicates.flatMap((ids, index) => ids.map(id => ({ id, group: index + 1 })))
    : data.unused.map(id => ({ id, group: 0 }))
})
const bytes = computed(() => selected.value.reduce((sum, id) => sum + (report.value?.sizes[id] ?? 0), 0))

function reset(tab = false) {
  duplicates.value = tab
  page.value = 1
  selected.value = []
  confirm.value = false
}
async function scan() {
  reset()
  report.value = undefined
  busy.value = true
  try {
    report.value = await filesApi.albumStorage()
  } catch {
    ElMessage.error('扫描失败，请重试')
  } finally {
    busy.value = false
  }
}
async function clean() {
  if (!confirm.value || busy.value || !selected.value.length) return
  busy.value = true
  try {
    const result = await filesApi.cleanupImages(selected.value)
    ElMessage.success('已清理 ' + result.count + ' 张图片，共 ' + size(result.size_bytes))
    emit('cleaned')
  } catch {
    reset()
    report.value = undefined
    ElMessage.warning('请重新扫描并核对清理结果')
  } finally {
    busy.value = false
  }
}
function closePreview() {
  preview.value = ''
  if (url.value) URL.revokeObjectURL(url.value)
  url.value = ''
}
async function inspect(id: string) {
  closePreview()
  preview.value = id
  try {
    const blob = await filesApi.getPreviewBlob(id)
    if (preview.value === id && !url.value) url.value = URL.createObjectURL(blob)
  } catch {
    if (preview.value === id) closePreview()
  }
}
onMounted(scan)
onBeforeUnmount(closePreview)
</script>

<template>
  <el-dialog :model-value="true" title="图片存储管理" width="min(700px, 95vw)" top="5vh"
    :close-on-click-modal="false" :close-on-press-escape="!preview && !busy" :show-close="!busy" @close="emit('close')">
    <div class="storage">
      <el-button v-if="!confirm" :loading="busy" @click="scan">{{ busy ? '扫描中' : '重新扫描' }}</el-button>
      <template v-if="report">
        <p>当前可见 {{ Object.keys(report.sizes).length }} 张 · 原图总大小 {{ size(report.total_bytes) }}</p>
        <div class="stats">
          <span>无引用<b>{{ report.complete ? size(report.unused_bytes) : '待核对' }}</b></span>
          <span>可清理 {{ report.eligible.length }} 张<b>{{ size(report.eligible_bytes) }}</b></span>
          <span>重复副本<b>{{ size(report.duplicate_bytes) }}</b></span>
        </div>
        <p v-if="!report.complete">部分文档尚未完成索引，已暂停无引用判断和清理。</p>
        <template v-if="confirm">
          <p role="alert">将永久删除以下 {{ selected.length }} 张原图（{{ size(bytes) }}），无法撤销。请确认它们未用于尚未保存的文档。</p>
          <ul><li v-for="id in selected" :key="id">{{ report.folders[id] }} · {{ report.names[id] }}</li></ul>
        </template>
        <template v-else>
          <el-button :type="!duplicates ? 'primary' : 'default'" @click="reset()">无引用图片 {{ report.unused.length }}</el-button>
          <el-button :type="duplicates ? 'primary' : 'default'" @click="reset(true)">重复图片 {{ report.duplicates.length }} 组</el-button>
          <p v-if="duplicates">同组文件的 SHA-256 和大小相同。每组扣除一份后统计副本大小，仅供核对。</p>
          <p v-else>仅可清理曾被文档使用、仍在附件目录且可见的非隐藏托管图片。文档、收藏、相册和封面正在使用的图片已排除。每次最多 100 张。</p>
          <p v-if="!rows.length">暂无可列出的图片</p>
          <div v-for="{ id, group } in rows.slice((page - 1) * 10, page * 10)" :key="id" class="row">
            <span v-if="group">第 {{ group }} 组</span>
            <label v-else-if="eligible.has(id)">
              <input v-model="selected" type="checkbox" :value="id" :aria-label="report.names[id]"
                :disabled="selected.length >= 100 && !selected.includes(id)" /> 选择
            </label>
            <span v-else>仅查看</span>
            <div><button @click="inspect(id)">{{ report.names[id] }}</button>
              <small>{{ report.folders[id] }} · {{ size(report.sizes[id]) }} · {{ id.slice(-8) }}</small>
            </div>
          </div>
          <el-pagination v-if="rows.length > 10" v-model:current-page="page" layout="prev, pager, next"
            :total="rows.length" :page-size="10" :pager-count="5" size="small" />
        </template>
        <DocumentImagePreview v-if="preview" :model-value="true" :image-url="url" :title="report.names[preview]"
          :loading="!url" @update:model-value="closePreview" />
      </template>
    </div>
    <template #footer>
      <el-button :disabled="busy" @click="confirm ? confirm = false : emit('close')">{{ confirm ? '返回' : '关闭' }}</el-button>
      <el-button v-if="confirm" type="danger" :loading="busy" @click="clean">确认永久删除</el-button>
      <el-button v-else-if="selected.length" type="danger" @click="confirm = true">核对清理 {{ selected.length }} 张 · {{ size(bytes) }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.storage { max-height: 65dvh; overflow: auto; overflow-wrap: anywhere; line-height: 1.6; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(85px, 1fr)); gap: 6px; margin-bottom: 14px; }
.stats span { padding: 8px; background: var(--el-fill-color-light); border-radius: 8px; }
b, small { display: block; }
.row { display: grid; grid-template-columns: 70px 1fr; align-items: center; padding: 8px 0; border-top: 1px solid var(--el-border-color); }
.row button { background: none; border: none; color: var(--el-color-primary); text-align: left; cursor: pointer; font: inherit; padding: 0; overflow-wrap: anywhere; }
label { padding: 10px 0; }
[role=alert] { color: var(--el-color-danger); }
</style>

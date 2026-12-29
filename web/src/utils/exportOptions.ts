import { h, ref } from 'vue'
import { ElMessageBox } from 'element-plus'
import { filesApi } from '@/api/files'
import { formatFileSize } from './format'

type Target = { file_id: string; original_name: string; mime_type?: string | null }
export type ExportMode = 'portable' | 'original' | 'images'

export async function exportOptions(files: Target[], preferImages = false): Promise<ExportMode | null> {
  if (!preferImages && !files.some(f => /\.(md|markdown|html?)$/i.test(f.original_name) ||
      /markdown|html/i.test(f.mime_type || ''))) return 'original'
  const plan = await filesApi.previewExport(files.map(f => f.file_id))
  if (!plan.documents || (!plan.images && files.length === 1)) return 'original'
  const mode = ref<ExportMode>(preferImages ? 'images' : 'portable')
  function choice(value: ExportMode, label: string) {
    return h('label', { style: 'display:block;margin:12px 0;cursor:pointer' }, [
      h('input', { type: 'radio', name: 'pfmt-export', checked: mode.value === value,
        onChange: () => { mode.value = value } }), ' ' + label
    ])
  }
  try {
    await ElMessageBox.confirm(() => h('div', [
      h('strong', files.length === 1 ? files[0].original_name : '已选 ' + files.length + ' 个文件'),
      h('p', '完整包包含 ' + plan.images + ' 张配图，预计 ' + formatFileSize(plan.size_bytes)),
      choice('portable', '完整图文 ZIP（按正文顺序编号，可重新导入）'),
      choice('original', '仅导出所选原文件'),
      plan.images ? choice('images', '仅导出图片 ZIP（去重）') : null,
      h('small', '导出文件不加密，请妥善保管。')
    ]), '导出文档', { confirmButtonText: '确认导出', cancelButtonText: '取消' })
    return mode.value
  } catch {
    return null
  }
}

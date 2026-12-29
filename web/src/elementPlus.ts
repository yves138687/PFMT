import type { App } from 'vue'
import * as ElementPlus from 'element-plus'

// Static references let Rollup omit unused components from the production build.
const components = [
  ElementPlus.ElAlert,
  ElementPlus.ElBreadcrumb,
  ElementPlus.ElBreadcrumbItem,
  ElementPlus.ElButton,
  ElementPlus.ElButtonGroup,
  ElementPlus.ElCheckbox,
  ElementPlus.ElColorPicker,
  ElementPlus.ElDescriptions,
  ElementPlus.ElDescriptionsItem,
  ElementPlus.ElDialog,
  ElementPlus.ElDrawer,
  ElementPlus.ElDropdown,
  ElementPlus.ElDropdownItem,
  ElementPlus.ElDropdownMenu,
  ElementPlus.ElEmpty,
  ElementPlus.ElForm,
  ElementPlus.ElFormItem,
  ElementPlus.ElIcon,
  ElementPlus.ElInput,
  ElementPlus.ElLoading,
  ElementPlus.ElOption,
  ElementPlus.ElPagination,
  ElementPlus.ElRadio,
  ElementPlus.ElRadioButton,
  ElementPlus.ElRadioGroup,
  ElementPlus.ElScrollbar,
  ElementPlus.ElSegmented,
  ElementPlus.ElSelect,
  ElementPlus.ElSkeleton,
  ElementPlus.ElSkeletonItem,
  ElementPlus.ElSwitch,
  ElementPlus.ElTabPane,
  ElementPlus.ElTable,
  ElementPlus.ElTableColumn,
  ElementPlus.ElTabs,
  ElementPlus.ElTag,
  ElementPlus.ElTooltip,
  ElementPlus.ElTree,
  ElementPlus.ElUpload
]

export function installElementPlus(app: App) {
  for (const component of components) app.use(component)
}

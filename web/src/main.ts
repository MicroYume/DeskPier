import { createApp, shallowRef, h, ref } from 'vue'
import type { AddressChange } from './console/Addresses.vue'
import type { LocalScan } from './console/LocalSkills.vue'
import type { LibraryChange } from './console/Library.vue'
import Dashboard from './Dashboard.vue'
import type { ToolCallRow } from './console/ToolCallRows.vue'
import { project, type GatewayState } from './model'
import css from './style.css?inline'

// The host owns authentication, polling, confirmations and mutations. Pass only
// display data and action names across the boundary, never the raw state.
export type Host = {
  logo: string
  native?: boolean
  pickFolder?: () => Promise<string>
  copyLocal?: (id: string, revision: number) => Promise<void>
  probeAddress?: (id: string, revision: number) => Promise<void>
  page?: (name: string) => void
  focus?: (id?: string) => void
  address?: (change: AddressChange) => Promise<string | boolean>
  scanSkills?: (path?: string) => Promise<LocalScan>
  installSkills?: (ticket: string, ids: string[], revision: number) => Promise<boolean>
  library?: (change: LibraryChange, workspace: string | undefined, revision: number) => boolean | void | Promise<boolean | void>
  simulate?: (scenario: string) => void
  controls?: (id?: string) => string[]
  setTools?: (id: string, names: string[], revision: number) => void | Promise<void>
  listCalls?: (id: string) => Promise<{ revision: number; rows: ToolCallRow[] }>
  clearCalls?: (id: string, revision: number) => void | Promise<void>
  perform?: (action: string, id?: string) => void | Promise<void>
}
export function mount(element: HTMLElement, state: GatewayState, host: Host) {
  const shadow = element.shadowRoot ?? element.attachShadow({ mode: 'open' })
  const sheet = new CSSStyleSheet()
  sheet.replaceSync(css)
  shadow.adoptedStyleSheets = [sheet]
  const root = document.createElement('div')
  shadow.replaceChildren(root)
  const snapshot = shallowRef(project(state))
  const busy = shallowRef(false)
  const dashboard = ref<InstanceType<typeof Dashboard>>()
  const app = createApp({ render: () => h(Dashboard, {
    ref: dashboard, data: snapshot.value, host, busy: busy.value, controls: host.controls?.() ?? [],
  }) })
  app.mount(root)
  return {
    editAddress(id: string) { dashboard.value?.editAddress(id) },
    navigate(page: string, ids?: string[]) { dashboard.value?.navigate(page, ids) },
    select(id: string, stay = false) { dashboard.value?.select(id, stay) },
    update(next: GatewayState) { snapshot.value = project(next) },
    setBusy(value: boolean) { busy.value = value },
    destroy() { app.unmount(); shadow.replaceChildren() },
  }
}

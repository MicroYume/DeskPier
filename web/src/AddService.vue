<script setup lang="ts">
import { computed, ref, onMounted, onBeforeUnmount, watch } from 'vue'
import { ChevronDown, ClipboardPaste, FolderPlus, Import, Plus } from '@lucide/vue'
const props = defineProps<{ controls: string[]; busy: boolean }>()
const emit = defineEmits<{ choose: [action: string] }>()
const options = [
  { id: 'folder', label: '添加本地目录', icon: FolderPlus },
  { id: 'json', label: '粘贴 JSON', icon: ClipboardPaste },
  { id: 'import', label: '从 Codex 导入', icon: Import },
]
const items = computed(() => options.filter(o => props.controls.includes(o.id)))
const open = ref(false)
const box = ref<HTMLElement>()
const trigger = ref<HTMLButtonElement>()
function dismiss(event: Event) {
  if (box.value && !event.composedPath().includes(box.value)) open.value = false
}
function close() {
  open.value = false
  trigger.value?.focus()
}
onMounted(() => {
  document.addEventListener('pointerdown', dismiss, true)
  document.addEventListener('focusin', dismiss, true)
})
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', dismiss, true)
  document.removeEventListener('focusin', dismiss, true)
})
watch(() => props.busy, value => { if (value) open.value = false })
</script>

<template>
  <div v-if="items.length" ref="box" class="add" @keydown.esc.stop="close">
    <button ref="trigger" class="primary" :disabled="busy" :aria-expanded="open" @click="open = !open">
      <Plus/>添加服务<ChevronDown/>
    </button>
    <div v-if="open" class="choices" role="group" aria-label="选择添加方式">
      <button v-for="item in items" :key="item.id" :disabled="busy" @click="close(); emit('choose', item.id)">
        <component :is="item.icon"/>{{ item.label }}
      </button>
    </div>
  </div>
</template>

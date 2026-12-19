<script setup lang="ts">
import { CircleAlert, Clock3, FileDiff, FileClock, KeyRound, RotateCcw } from '@lucide/vue'
import type { Overview } from './model'
import type { Host } from './main'

defineProps<{ service: Overview['rows'][number]; host: Host; controls: string[]; busy: boolean }>()

const actions = {
  approval: { icon: FileClock, label: '查看申请' },
  connect: { icon: KeyRound, label: '核对授权' },
  draft: { icon: FileDiff, label: '预览草稿' },
  recovery: { icon: RotateCcw, label: '查看恢复' },
  expired: { icon: Clock3, label: '重新连接' },
  verification: { icon: CircleAlert, label: '检查连接' },
  service: { icon: CircleAlert, label: '检查服务' },
}
</script>

<template>
  <ul v-if="service.issues.length" class="issues">
    <li v-for="issue in service.issues" :key="issue.kind">
      <component :is="actions[issue.kind].icon" />
      <div>
        <strong>{{ issue.title }}</strong>
        <p>{{ issue.hint }}</p>
      </div>
      <button
        v-if="host.perform && controls.includes(issue.kind)"
        type="button"
        class="action"
        :disabled="busy"
        @click="host.perform(issue.kind, service.id)"
      >
        {{ actions[issue.kind].label }}
      </button>
    </li>
  </ul>
</template>

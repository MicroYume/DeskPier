<script setup lang="ts">
import type { Overview } from './model'
import { computed } from 'vue'
const props = defineProps<{ data: Overview; logo: string }>()
const authorization = computed(() => {
  if (props.data.authorized) return `${props.data.authorized} 项已授权`
  if (props.data.rows.some(s => s.remote === '待本机确认')) return '待本机确认'
  return '暂无授权'
})
</script>

<template>
  <section class="route" aria-label="公网连接状态">
    <div class="node">
      <span class="device"><img :src="logo" alt=""></span>
      <strong>DeskPier</strong>
      <span class="status running">本机在线</span>
    </div>
    <div class="wire" :class="{ lit: data.forwarding }"></div>
    <div class="node">
      <span class="device">
        <svg viewBox="0 0 40 40" aria-hidden="true">
          <circle v-for="n in 9" :key="n" :cx="8 + ((n-1) % 3) * 12" :cy="8 + Math.floor((n-1) / 3) * 12"
                  r="4.8" :fill="[4,5,6,8].includes(n) ? '#202633' : '#cdd3df'" />
        </svg>
      </span>
      <strong>Tailscale</strong>
      <span class="status" :class="{ running: data.forwarding, error: data.tunnel === '转发异常' }">{{ data.tunnel }}</span>
    </div>
    <div class="wire" :class="{ lit: data.forwarding && data.authorized }"></div>
    <div class="node">
      <span class="device">
        <svg viewBox="0 0 40 40" aria-hidden="true">
          <defs><linearGradient id="spark" x1="0" y1="1" x2="1" y2="0">
            <stop stop-color="#22b8b5"/><stop offset=".43" stop-color="#367df8"/>
            <stop offset=".7" stop-color="#8764e7"/><stop offset="1" stop-color="#f27b7e"/>
          </linearGradient></defs>
          <path d="M20 0C22.2 12.5 27.5 17.8 40 20 27.5 22.2 22.2 27.5 20 40 17.8 27.5 12.5 22.2 0 20 12.5 17.8 17.8 12.5 20 0Z" fill="url(#spark)" />
        </svg>
      </span>
      <strong>Gemini</strong>
      <span class="status" :class="{ running: data.authorized }">{{ authorization }}</span>
    </div>
  </section>
</template>

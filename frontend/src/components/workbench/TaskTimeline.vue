<template>
  <section class="task-timeline" aria-label="任务时间线">
    <ol class="steps">
      <li v-for="step in steps" :key="step.key" class="step" :class="step.status">
        <span class="dot" aria-hidden="true"></span>
        <div class="step-body">
          <strong>{{ step.label }}</strong>
          <small v-if="step.detail">{{ step.detail }}</small>
          <small v-if="step.time" class="mono">{{ shortTime(step.time) }}</small>
        </div>
      </li>
    </ol>

    <div v-if="pendingItems.length" class="pending">
      <h4>待确认事项</h4>
      <ul>
        <li v-for="(item, idx) in pendingItems" :key="idx" :class="item.kind">{{ item.text }}</li>
      </ul>
    </div>

    <div v-if="sections.length" class="sections">
      <h4>章节进度（{{ sections.length }}）</h4>
      <ul>
        <li v-for="sec in sections" :key="sec.id"><span>{{ sec.title }}</span><em>完成</em></li>
      </ul>
    </div>

    <div v-if="events.length" class="events">
      <h4>业务时间线</h4>
      <ul>
        <li v-for="ev in visibleEvents" :key="ev.eventId || ev.seq" :class="ev.type">
          <span class="ev-time mono">{{ ev.time ? shortTime(ev.time) : `#${ev.seq}` }}</span>
          <span class="ev-msg">{{ ev.message || ev.stage || ev.type }}</span>
        </li>
      </ul>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { TimelineEntry, TimelineStep } from '../composables/useTaskTimeline'

const props = defineProps<{
  steps: TimelineStep[]
  events: TimelineEntry[]
  pendingItems: Array<{ kind: string; text: string }>
  sections: Array<{ id: string; title: string; done: boolean }>
}>()

const visibleEvents = computed(() => props.events.filter((ev) => ev.type !== 'heartbeat').slice(-12).reverse())

function shortTime(value: string) {
  if (!value) return ''
  if (/^\d+(\.\d+)?$/.test(value)) {
    const d = new Date(Number(value) * 1000)
    return Number.isNaN(d.getTime()) ? value : d.toLocaleTimeString()
  }
  return value.replace('T', ' ').slice(11, 19) || value.slice(0, 19)
}
</script>

<style scoped>
.task-timeline{border-top:1px solid var(--color-border,#cbd5dc);padding-top:12px;margin-bottom:12px;font-size:12px}
.steps{list-style:none;margin:0 0 10px;padding:0;display:flex;gap:4px;flex-wrap:wrap}
.step{display:flex;align-items:flex-start;gap:5px;padding:4px 8px;border-radius:6px;background:#f1f4f6;color:#637066;flex:1 1 110px;min-width:96px}
.step .dot{width:8px;height:8px;border-radius:50%;margin-top:3px;background:#b8c4c9;flex-shrink:0}
.step strong{font-weight:600;display:block;font-size:12px}
.step small{display:block;color:#758178;font-size:11px;line-height:1.3}
.step.active{background:#e3eefc;color:#1f5fa8}.step.active .dot{background:#1f5fa8}
.step.done{background:#d7e6d4;color:#35613b}.step.done .dot{background:#35613b}
.step.failed{background:#ead6d4;color:#8a3b34}.step.failed .dot{background:#8a3b34}
.step.cancelled{background:#f1e6d8;color:#8a5a2b}.step.cancelled .dot{background:#8a5a2b}
h4{margin:8px 0 4px;font-size:11px;color:#637066;letter-spacing:.4px;text-transform:uppercase}
.pending ul,.sections ul,.events ul{list-style:none;margin:0;padding:0}
.pending li{padding:4px 8px;border-left:3px solid #c98a1b;background:#fff7e0;margin-bottom:4px;border-radius:0 4px 4px 0}
.pending li.approval{border-left-color:#1f5fa8;background:#eaf2fb}
.pending li.error{border-left-color:#b3261e;background:#fdecea}
.sections li{display:flex;justify-content:space-between;padding:2px 0;border-bottom:1px dashed #e2e8ec}
.sections em{font-style:normal;color:#35613b}
.events li{display:flex;gap:8px;padding:2px 0;color:#52616b}
.ev-time{flex-shrink:0;color:#8a958b;font-size:11px}
.ev-msg{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.events li.error .ev-msg{color:#8a3b34}
.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace}
</style>

<script setup lang="ts">
import { computed, ref, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { BookOpen, Plus, Minus, TextSelect } from 'lucide-vue-next'
import { readRange, segments, type Mark, type Offsets } from './evidence'
import type { Citation } from './model'
const props = defineProps<{ map: Offsets; marks: Mark[]; active?: Mark; selectable: boolean }>()
const emit = defineEmits<{ add: [citation: Citation] }>()
const paper = ref<HTMLElement>(),
  viewport = ref<HTMLElement>()
const size = ref(17),
  selected = ref<Citation>(),
  hint = ref('')
const chunks = computed(() => segments(props.map, props.marks, props.active))
function capture() {
  const sel = window.getSelection()
  selected.value = undefined
  hint.value = ''
  if (!paper.value || !props.selectable || !sel?.rangeCount || sel.isCollapsed) return
  try {
    selected.value = readRange(paper.value, sel.getRangeAt(0), props.map)
  } catch (e) {
    if (paper.value.contains(sel.anchorNode) || paper.value.contains(sel.focusNode))
      hint.value = (e as Error).message
  }
}
function add() {
  if (selected.value) {
    emit('add', selected.value)
    selected.value = undefined
    window.getSelection()?.removeAllRanges()
  }
}
function locate() {
  const target = paper.value?.querySelector('.current')
  if (target && viewport.value) {
    const rect = target.getBoundingClientRect()
    const box = viewport.value.getBoundingClientRect()
    viewport.value.scrollTop += rect.top - box.top - Math.max(12, (box.height - rect.height) / 2)
  } else if (viewport.value) viewport.value.scrollTop = 0
}
watch(
  () => props.selectable,
  () => {
    selected.value = undefined
    hint.value = ''
  },
)
watch(
  () => props.active,
  () => nextTick(locate),
)
onMounted(() => {
  document.addEventListener('selectionchange', capture)
  locate()
})
onUnmounted(() => document.removeEventListener('selectionchange', capture))
defineExpose({ locate })
</script>
<template>
  <section class="reader">
    <div class="tools">
      <h2><BookOpen />合同原文</h2>
      <div>
        <button aria-label="缩小字号" :disabled="size <= 14" @click="size--"><Minus /></button
        >{{ size }} px<button aria-label="放大字号" :disabled="size >= 23" @click="size++">
          <Plus />
        </button>
      </div>
    </div>
    <div ref="viewport" class="viewport" tabindex="0" aria-label="合同阅读区">
      <article
        ref="paper"
        class="paper"
        data-testid="paper"
        lang="en"
        :style="{ fontSize: size + 'px' }"
      >
        <span v-for="s in chunks" :key="s.start" :class="[s.kind, { current: s.selected }]">{{
          s.text
        }}</span>
      </article>
    </div>
    <div class="foot" v-if="selectable">
      <small
        ><TextSelect />{{
          hint ||
          (selected ? '已选 [' + selected.start + ', ' + selected.end + ')' : '在正文中选取人工证据')
        }}</small
      >
      <button :disabled="!selected" @mousedown.prevent @click="add"><Plus />添加证据</button>
    </div>
    <div v-else class="foot">
      <small><i class="machine" />机器证据</small><small><i class="human" />人工证据</small>
    </div>
  </section>
</template>

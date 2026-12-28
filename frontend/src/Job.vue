<script setup lang="ts">
import { executionSummary } from './model'
import { onUnmounted, ref, shallowRef } from 'vue'
import { useRoute } from 'vue-router'
import { LoaderCircle, ArrowLeft } from 'lucide-vue-next'
import { uuid, type Progress, type Report, type Workspace } from './model'
import { acceptVersion, progress, workspace, report, message } from './api'
import { sequence, useWrite } from './session'
import Work from './Work.vue'
import Final from './Final.vue'
const route = useRoute()
const id = String(route.params.jobId).toLowerCase(),
  final = !!route.meta.report
const reads = sequence(),
  state = shallowRef<Progress>(),
  job = shallowRef<Workspace>(),
  result = shallowRef<Report>()
const loading = ref(false),
  failure = ref(''),
  notice = ref(''),
  stalled = ref(false),
  conflicted = ref(false)
let floor = 0
const { submit, busy, error, pending } = useWrite(
  (_, version) => {
    floor = version
    conflicted.value = false
    notice.value = '已保存操作 · 版本 ' + version
    load()
  },
  (info) => {
    conflicted.value = true
    notice.value = info + ' 旧草稿已清除，未自动重放。请按最新状态核对。'
    load()
  },
)
function load() {
  if (!uuid.test(id)) {
    failure.value = '任务地址无效，请检查任务编号。'
    return
  }
  failure.value = ''
  loading.value = true
  stalled.value = false
  const since = Date.now()
  reads.start(
    async (signal) => {
      if (final) {
        const data = await report(id, signal)
        if (!signal.aborted) {
          result.value = data
          loading.value = false
        }
        return false
      }
      if (!job.value) {
        const p = await progress(id, signal)
        if (signal.aborted) return false
        state.value = p
        floor = Math.max(floor, p.review_version)
        if (p.status === 'FAILED') {
          failure.value = '机器审查执行失败，请检查本地 Worker 后新建审查。'
          loading.value = false
          return false
        }
        if (['QUEUED', 'RUNNING'].includes(p.status)) {
          stalled.value = Date.now() - since > 12000
          return true
        }
      }
      const next = await workspace(id, signal)
      if (signal.aborted) return false
      acceptVersion(next.review_version, floor)
      floor = next.review_version
      job.value = next
      loading.value = false
      return false
    },
    (e) => {
      failure.value = message(e)
      loading.value = false
    },
  )
}
onUnmounted(reads.stop)
load()
</script>
<template>
  <main v-if="failure" class="empty sheet">
    <h2>暂时无法{{ final ? '查看报告' : '打开工作台' }}</h2>
    <p role="alert">{{ failure }}</p>
    <p v-if="notice">{{ notice }}</p>
    <RouterLink :to="final && uuid.test(id) ? '/jobs/' + id : '/'"
      ><ArrowLeft />返回{{ final && uuid.test(id) ? '工作台' : '新建审查' }}</RouterLink
    >
    <button v-if="uuid.test(id)" @click="load">重新读取</button>
  </main>
  <Final v-else-if="result" :report="result" />
  <Work
    v-else-if="job"
    :job="job"
    :locked="loading || !!pending"
    :notice="notice"
    :conflict="conflicted"
    :error="error"
    :retry="!!pending && !busy"
    @save="submit"
    @retry="submit()"
    @dismiss="notice = ''"
  />
  <main v-else class="empty sheet" role="status">
    <h2>
      <LoaderCircle class="spin" />{{
        state?.status === 'QUEUED'
          ? '审查任务已排队'
          : state?.status === 'RUNNING'
            ? '正在审查条款'
            : final
              ? '读取最终报告'
              : '正在打开工作台'
      }}
    </h2>
    <template v-if="state"
      ><p>{{ state.title }} · {{ state.completed_items }} / {{ state.total_items }}</p>
      <p>{{ executionSummary(state) }}</p>
      <progress :value="state.completed_items" :max="state.total_items" />
      <p>成功 {{ state.success_items }} · 失败 {{ state.failed_items }}</p>
      <p v-if="stalled">等待时间较长，请检查 Worker 是否运行，执行配置须与该任务一致。</p></template
    >
    <RouterLink to="/">返回新建审查</RouterLink>
  </main>
</template>

<script setup lang="ts">
import { executionSummary } from './model'
import { computed, ref, shallowRef, watch, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import {
  ArrowRight,
  RefreshCw,
  ChevronRight,
  Check,
  FileCheck2,
  Crosshair,
  ScanText,
  X,
  PenLine,
  AlertTriangle,
  ArrowLeft,
  Info,
  CheckCircle2,
  Clock3,
  Layers3,
} from 'lucide-vue-next'
import Reader from './Reader.vue'
import {
  clauses,
  order,
  labels,
  confidence,
  reason,
  statuses,
  sources,
  type Workspace,
  type Clause,
  type Citation,
  type Verdict,
} from './model'
import { Offsets, hit, validText, lengthOf, type Mark } from './evidence'
import { change, type Operation } from './api'

const props = defineProps<{
  job: Workspace
  locked: boolean
  notice: string
  conflict: boolean
  error: string
  retry: boolean
}>()
const emit = defineEmits<{ save: [op: Operation]; retry: []; dismiss: [] }>()
const route = useRoute()
const job = computed(() => props.job)
const rows = computed(() => order.map((c) => job.value.items.find((i) => i.clause === c)!))
const first = computed(() => rows.value.find((i) => i.review_status === 'PENDING'))
const requested = route.query.clause as Clause
const key = ref<Clause>(order.includes(requested) ? requested : (first.value?.clause ?? order[0]))
const item = computed(() => rows.value.find((i) => i.clause === key.value)!)
const machine = computed(() => item.value.machine)
const map = computed(() => new Offsets(job.value.contract_text))
const blocked = computed(() => job.value.review_status === 'BUDGET_REQUIRED')
const budget = ref(Math.max(2, job.value.mandatory))
const mode = ref<'CONFIRM' | 'CORRECT'>('CONFIRM'),
  verdict = ref<Verdict>('PRESENT'),
  note = ref('')
const evidence = ref<Citation[]>([]),
  problem = ref(''),
  tab = ref('详情')
const active = shallowRef<Mark>(),
  reader = ref<InstanceType<typeof Reader>>(),
  panel = ref<HTMLElement>(),
  dialog = ref<HTMLDialogElement>()
const canEdit = computed(
  () => !blocked.value && item.value.review_status === 'PENDING' && item.value.can_correct,
)
const correcting = computed(() => canEdit.value && mode.value === 'CORRECT')
const selectable = computed(() => correcting.value && verdict.value === 'PRESENT' && !props.locked)
const machineHits = computed(() => machine.value.spans.map((s) => hit(s, map.value)))
const human = computed(() =>
  item.value.decision?.action === 'CORRECT'
    ? (item.value.decision.evidence as Citation[])
    : correcting.value && verdict.value === 'PRESENT'
      ? evidence.value
      : [],
)
const marks = computed<Mark[]>(() => [
  ...machineHits.value.flatMap((c) => (c ? [{ ...c, kind: 'machine' as const }] : [])),
  ...human.value.map((c) => ({ ...c, kind: 'human' as const })),
])
const finalLabel = computed(() =>
  mode.value === 'CORRECT'
    ? labels[verdict.value]
    : machine.value.present
      ? labels[machine.value.present]
      : '—',
)
const invalid = computed(() =>
  correcting.value
    ? verdict.value === 'PRESENT' && !evidence.value.length
      ? '请先从原文添加证据'
      : !validText(note.value, 2000)
        ? '请填写 1–2000 字符的复核说明'
        : ''
    : !item.value.can_confirm
      ? '该项仅可纠正'
      : '',
)
watch(tab, async (value) => {
  await nextTick()
  if (value === '原文') reader.value?.locate()
  if (window.matchMedia('(max-width:860px)').matches) window.scrollTo(0, 0)
})
function reset() {
  mode.value = item.value.can_confirm ? 'CONFIRM' : 'CORRECT'
  note.value = ''
  evidence.value = []
  verdict.value = 'PRESENT'
  problem.value = ''
  active.value = marks.value.find((m) => m.kind === 'human') ?? marks.value[0]
  if (panel.value) panel.value.scrollTop = 0
  nextTick(() => reader.value?.locate())
}
watch(job, (_, previous) => {
  if (previous.review_status === 'BUDGET_REQUIRED' && first.value) key.value = first.value.clause
})
watch([key, job], reset, { immediate: true })
watch([mode, verdict], () => {
  active.value = marks.value[0]
  problem.value = ''
})
function select(c: Clause) {
  if (props.locked) return
  if (
    c !== key.value &&
    (note.value || evidence.value.length) &&
    !window.confirm('切换条款会清除未提交的草稿，继续吗？')
  )
    return
  key.value = c
  tab.value = '详情'
}
function pick() {
  tab.value = '原文'
  reader.value?.locate()
  reader.value?.$el.querySelector('.viewport')?.focus({ preventScroll: true })
}
function jump(c: Citation, kind: Mark['kind']) {
  tab.value = '原文'
  active.value = { ...c, kind }
  nextTick(() => reader.value?.locate())
}
function add(c: Citation) {
  if (!selectable.value) return
  if (evidence.value.length >= 10) problem.value = '最多添加 10 条证据'
  else if (evidence.value.some((x) => x.start === c.start && x.end === c.end))
    problem.value = '该区间已添加'
  else {
    evidence.value.push(c)
    active.value = { ...c, kind: 'human' }
    problem.value = ''
  }
  tab.value = '详情'
}
function remove(index: number) {
  evidence.value.splice(index, 1)
  active.value = marks.value[0]
  problem.value = ''
}
function adjust() {
  const j = job.value
  if (
    !props.locked &&
    blocked.value &&
    j.can_adjust_budget &&
    Number.isInteger(budget.value) &&
    budget.value >= j.mandatory &&
    budget.value > j.effective_max_reviews &&
    budget.value <= 6
  )
    emit('save', change(j.job_id, { expected_version: j.review_version, max_reviews: budget.value }))
}
function confirmDecision() {
  dialog.value?.close()
  if (props.locked || invalid.value || !canEdit.value) return
  const expected_version = job.value.review_version
  const body =
    mode.value === 'CONFIRM'
      ? { action: 'CONFIRM' as const, expected_version }
      : {
          action: 'CORRECT' as const,
          expected_version,
          present: verdict.value,
          note: note.value,
          ...(verdict.value === 'PRESENT' ? { evidence: evidence.value } : {}),
        }
  emit('save', change(job.value.job_id, body, key.value))
}
</script>
<template>
  <main class="work" :data-version="job.review_version">
    <div class="jobbar">
      <RouterLink to="/" aria-label="返回新建审查"><ArrowLeft /></RouterLink>
      <div class="jobname">
        <h1>{{ job.title }}</h1>
        <small
          >初始名额 {{ job.max_reviews }}　生效名额 {{ job.effective_max_reviews }}　复核版本 v{{
            job.review_version
          }}</small
        >
      </div>
      <RouterLink
        class="primary"
        v-if="job.review_status === 'COMPLETED'"
        :to="'/jobs/' + job.job_id + '/report'"
        ><FileCheck2 />查看最终报告</RouterLink
      >
      <button v-else-if="first" :disabled="locked" @click="select(first.clause)">
        待复核 {{ job.pending_reviews }} 项 <ChevronRight />
      </button>
    </div>
    <div class="notice" data-testid="execution">{{ executionSummary(job) }}</div>
    <div v-if="locked && !retry" role="status" class="notice">正在同步复核状态…</div>
    <div v-else-if="notice" class="notice" :class="{ warn: conflict }" role="status">
      <Info />{{ notice }}<button aria-label="关闭提示" @click="emit('dismiss')"><X /></button>
    </div>
    <div v-if="error" role="alert" class="writeError">
      {{ error }}<button v-if="retry" @click="emit('retry')"><RefreshCw />重试原请求</button>
    </div>
    <div v-if="blocked" class="budget">
      <AlertTriangle />
      <div>
        <strong>人工预算不足 · 缺 {{ job.shortfall }} 个名额</strong>
        <p>
          当前 {{ job.effective_max_reviews }} 个名额，强制复核
          {{ job.mandatory }} 项，暂不能分配。追加后复用机器结果，仅可调整一次。
        </p>
      </div>
      <label
        >新总名额（{{ job.mandatory }}–6）<select
          v-model="budget"
          :disabled="locked || !job.can_adjust_budget"
        >
          <option v-for="n in 7 - job.mandatory" :key="n" :value="job.mandatory + n - 1">
            {{ job.mandatory + n - 1 }}
          </option>
        </select></label
      >
      <button class="primary" :disabled="locked || !job.can_adjust_budget" @click="adjust">
        追加名额
      </button>
    </div>
    <div class="tabs">
      <button
        v-for="name in ['条款', '原文', '详情']"
        :key="name"
        :aria-pressed="tab === name"
        @click="tab = name"
      >
        {{ name }}
      </button>
    </div>
    <div class="workspace">
      <aside class="rail" :class="{ mobile: tab === '条款' }">
        <h2><Layers3 />审查条款 <small>6</small></h2>
        <button
          v-for="(row, i) in rows"
          :key="row.clause"
          :data-clause="row.clause"
          :class="{ chosen: key === row.clause }"
          :disabled="locked"
          @click="select(row.clause)"
        >
          <span class="no">0{{ i + 1 }}</span
          ><span
            >{{ clauses[row.clause][0] }}
            <small :class="row.review_status"
              ><Clock3 v-if="row.review_status === 'PENDING'" /><CheckCircle2
                v-else-if="row.review_status === 'RESOLVED'"
              /><Check v-else-if="row.review_status === 'AUTO'" />{{ statuses[row.review_status]
              }}{{ row.machine.status === 'FAILED' ? ' · 机器失败' : '' }}</small
            ></span
          >
          <ChevronRight v-if="key === row.clause" />
        </button>
        <div v-if="!blocked" class="completion">
          <div class="between">
            人工复核进度 <b>{{ job.completed_reviews }} / {{ job.required_reviews }}</b>
          </div>
          <progress :value="job.completed_reviews" :max="job.required_reviews || 1" />
        </div>
      </aside>
      <Reader
        :key="key"
        ref="reader"
        :class="{ mobile: tab === '原文' }"
        :map="map"
        :marks="marks"
        :active="active"
        :selectable="selectable"
        @add="add"
      />
      <aside class="panel" ref="panel" :class="{ compact: correcting, mobile: tab === '详情' }">
        <div class="section">
          <div class="between">
            <h2>{{ clauses[key][0] }}</h2>
            <span class="tag" :class="item.review_status">{{ statuses[item.review_status] }}</span>
          </div>
          <small>{{ clauses[key][1] }}</small>
          <div class="machineLine">
            <ScanText />机器判定
            <small>{{ machine.status === 'FAILED' ? '执行失败' : '执行成功' }}</small>
          </div>
          <div class="between result">
            <strong>{{ machine.present ? labels[machine.present] : '无判定' }}</strong
            ><span title="离线演示输出，未校准"
              >置信度 <b>{{ confidence(machine.confidence) }}</b></span
            >
          </div>
          <p>{{ !item.review_reason && blocked ? '等待预算分配' : reason(item.review_reason) }}</p>
          <small v-if="job.judge_mode !== 'mock' && machine.error_code">
            {{ job.judge_mode === 'live' ? '受控调用' : '模拟调用' }} · {{ machine.error_code }}
          </small>
          <div v-if="!machine.spans.length" class="noquote">无机器引用</div>
          <div v-for="(s, i) in machine.spans" :key="i" class="quote">
            <small
              >原始引用 ·
              {{
                machineHits[i] ? (s.matched === 'exact' ? '精确匹配' : '空白归一化') : '无法定位'
              }}</small
            >
            <p>{{ s.quote }}</p>
            <p v-if="machineHits[i] && s.matched === 'normalized'">原文 · {{ s.original_text }}</p>
            <button class="link" v-if="machineHits[i]" @click="jump(machineHits[i]!, 'machine')">
              <Crosshair />定位原文 [{{ s.start }}, {{ s.end }})
            </button>
          </div>
        </div>
        <div class="section" v-if="canEdit">
          <h2><PenLine />人工复核</h2>
          <fieldset :disabled="locked">
            <div v-if="item.can_confirm" class="switch">
              <button :aria-pressed="mode === 'CONFIRM'" @click="mode = 'CONFIRM'">确认机器判定</button
              ><button :aria-pressed="correcting" @click="mode = 'CORRECT'">纠正判定</button>
            </div>
            <p v-if="!correcting">将正式保存机器判定与对应证据。</p>
            <template v-else>
              <small v-if="!item.can_confirm">该项须由人工纠正，不能直接确认。</small>
              <strong>最终判定</strong>
              <div class="switch">
                <button :aria-pressed="verdict === 'PRESENT'" @click="verdict = 'PRESENT'">存在</button
                ><button :aria-pressed="verdict === 'ABSENT'" @click="verdict = 'ABSENT'">不存在</button>
              </div>
              <template v-if="verdict === 'PRESENT'">
                <div class="between">
                  <strong>人工证据 · {{ evidence.length }} / 10</strong>
                  <button
                    class="link pick"
                    @click="pick"
                  >
                    <Crosshair />{{ evidence.length ? '继续选取' : '前往原文选取证据' }}
                  </button>
                </div>
                <small class="bad" v-if="problem">{{ problem }}</small></template
              >
            </template>
            <div class="manual quote" v-for="(s, i) in human" :key="i">
              <p>{{ s.quote }}</p>
              <div class="between">
                <button class="link" @click="jump(s, 'human')">定位 [{{ s.start }}, {{ s.end }})</button
                ><button @click="remove(i)" aria-label="移除证据"><X /></button>
              </div>
            </div>
            <template v-if="correcting"
              ><label for="note"
                >复核说明 <small>{{ lengthOf(note) }} / 2000</small></label
              >
              <textarea v-model="note" id="note" placeholder="说明判定依据…" rows="2" />
            </template>
            <small v-if="invalid">{{ invalid }}</small>
            <button class="wide primary" :disabled="!!invalid || locked" @click="dialog?.showModal()">
              提交复核 · {{ finalLabel }} <ArrowRight />
            </button>
          </fieldset>
        </div>
        <div class="section" v-else>
          <h2>{{ blocked ? '等待追加名额' : sources[item.final_source!] }}</h2>
          <p>
            {{
              blocked
                ? '尚未形成复核计划。'
                : item.decision
                  ? '已保存，决定不可撤销。'
                  : '此项无需人工操作。'
            }}
          </p>
          <template v-if="item.decision"
            ><strong>最终判定 · {{ labels[item.decision.final_present] }}</strong>
            <p>{{ item.decision.note }}</p></template
          >
          <div v-for="(s, i) in human" :key="i" class="manual quote">
            <p>{{ s.quote }}</p>
            <button class="link" @click="jump(s, 'human')">
              定位人工证据 [{{ s.start }}, {{ s.end }})
            </button>
          </div>
          <button v-if="first" :disabled="locked" @click="select(first.clause)">
            下一条待复核 <ArrowRight />
          </button>
        </div>
      </aside>
    </div>
    <dialog ref="dialog" aria-labelledby="confirm">
      <h2 id="confirm">确认保存人工决定？</h2>
      <p>
        {{ clauses[key][0] }} · {{ correcting ? '人工纠正' : '确认机器判定' }}为「{{
          finalLabel
        }}」。提交后不可撤销。
      </p>
      <div class="between">
        <button autofocus @click="dialog?.close()">取消</button
        ><button :disabled="locked" class="primary" @click="confirmDecision">确认保存</button>
      </div>
    </dialog>
  </main>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  ArrowRight,
  FileText,
  SlidersHorizontal,
  RefreshCw,
  BookOpenText,
  LockKeyhole,
  FlaskConical,
} from 'lucide-vue-next'
import { create, health, message } from './api'
import { validText, lengthOf } from './evidence'
import { sample, title as example } from './demo'
import { useWrite } from './session'
const router = useRouter()
const created = ref(false)
const title = ref(''),
  text = ref(''),
  budget = ref(2),
  status = ref(''),
  offline = ref(false),
  attempted = ref(false)
const { submit, busy, error, pending } = useWrite((id) => {
  created.value = true
  void router.push('/jobs/' + id)
})
const warning = computed(() =>
  !validText(title.value, 200)
    ? '请输入 1–200 字符的非空白标题'
    : !validText(text.value, 100000)
      ? '请输入 1–100000 字符的非空白合同正文'
      : !Number.isInteger(budget.value) || budget.value < 0 || budget.value > 6
        ? '请选择 0 至 6 个名额'
        : '',
)
let controller: AbortController
async function connect() {
  controller?.abort()
  controller = new AbortController()
  const { signal } = controller
  status.value = '正在连接'
  offline.value = false
  try {
    const mode = await health(signal)
    if (!signal.aborted)
      status.value = mode === 'mock' ? '服务在线 · Mock' : '服务在线 · 离线协议模拟'
  } catch (e) {
    if (!signal.aborted) {
      offline.value = true
      status.value = message(e)
    }
  }
}
onMounted(connect)
onUnmounted(() => controller.abort())
function load(n: number) {
  if (
    ((text.value && text.value !== sample) || (title.value && title.value !== example)) &&
    !confirm('用合成示例替换当前输入？')
  )
    return
  title.value = example
  text.value = sample
  budget.value = n
  error.value = ''
}
function start() {
  attempted.value = true
  if (!warning.value && !pending.value && !created.value)
    void submit(create({ title: title.value, contract_text: text.value, max_reviews: budget.value }))
}
</script>
<template>
  <main class="create wrap">
    <div class="headline">
      <div>
        <h1>新建合同审查</h1>
        <p>导入英文纯文本，审查六类条款并逐条核对原文证据。</p>
      </div>
      <button class="health link" :class="{ bad: offline }" @click="connect" aria-label="重新检测服务">
        <i />{{ status }}<RefreshCw :size="14" />
      </button>
    </div>
    <form @submit.prevent="start" autocomplete="off">
      <fieldset class="editor sheet" :disabled="!!pending">
        <h2><FileText />合同内容</h2>
        <label for="name"
          >合同标题 <small>{{ lengthOf(title) }} / 200</small></label
        >
        <input id="name" v-model="title" placeholder="输入合同名称" />
        <label for="contract"
          >合同原文 <small>{{ lengthOf(text).toLocaleString('en-US') }} / 100,000</small></label
        >
        <textarea
          id="contract"
          v-model="text"
          spellcheck="false"
          placeholder="在此粘贴英文合同，或加载合成示例…"
        />
        <small class="muted">保留空格与段落，浏览器换行统一为 LF。</small>
      </fieldset>
      <aside>
        <section class="sample">
          <div><BookOpenText /> 演示合同</div>
          <h3>软件许可与支持协议</h3>
          <p>英文合成文本 · 7 个章节</p>
          <button type="button" :disabled="!!pending" @click="load(2)">
            加载示例合同 <ArrowRight />
          </button>
          <button class="link" type="button" :disabled="!!pending" @click="load(0)">演示预算不足</button>
        </section>
        <fieldset class="sheet settings" :disabled="!!pending">
          <h2><SlidersHorizontal />审查设置</h2>
          <div class="between"><strong>人工复核名额</strong><small>共 6 条</small></div>
          <div class="numbers">
            <button
              v-for="n in 7"
              :key="n"
              type="button"
              :aria-pressed="budget === n - 1"
              @click="budget = n - 1"
            >
              {{ n - 1 }}
            </button>
          </div>
          <p>
            {{
              budget
                ? '优先分配给强制复核项，其余按机器置信度从低到高分配。'
                : '若存在强制复核项，需追加名额后才能继续。'
            }}
          </p>
          <div class="privacy"><LockKeyhole />仅限合成文本，合同明文保存在本机。无生产身份认证。</div>
          <p v-if="warning && attempted" role="alert">{{ warning }}</p>
          <button class="primary wide" type="submit">
            {{ busy ? '正在创建…' : '创建审查任务' }}<ArrowRight />
          </button>
        </fieldset>
        <div v-if="error" role="alert">
          {{ error }}<button v-if="pending" type="button" @click="submit()">重试原请求</button>
        </div>
        <small v-if="text === sample" class="loaded"
          ><FlaskConical />已加载合成示例，可编辑后提交。</small
        >
      </aside>
    </form>
  </main>
</template>

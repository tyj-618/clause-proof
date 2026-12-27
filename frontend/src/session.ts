import { onUnmounted, ref, shallowRef } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate } from 'vue-router'
import { ApiError, message, send, type Operation } from './api'

// One frozen operation per page. Never convert a failed post-write read into another POST.
export function useWrite(
  done: (id: string, version: number) => void,
  conflict?: (info: string) => void,
) {
  const busy = ref(false),
    error = ref(''),
    pending = shallowRef<Operation>()
  const life = new AbortController()
  const canLeave = () =>
    !pending.value || window.confirm('提交结果尚未确认。离开后将丢失重试信息，仍要继续吗？')
  onBeforeRouteLeave(canLeave)
  onBeforeRouteUpdate(canLeave)
  function guard(e: BeforeUnloadEvent) {
    if (pending.value) {
      e.preventDefault()
      e.returnValue = true
    }
  }
  window.addEventListener('beforeunload', guard)
  onUnmounted(() => {
    life.abort()
    window.removeEventListener('beforeunload', guard)
  })
  async function submit(op?: Operation) {
    if (busy.value || life.signal.aborted) return
    const current = pending.value ?? op
    if (!current) return
    pending.value = current
    busy.value = true
    error.value = ''
    try {
      const res = await send(current, life.signal)
      if (life.signal.aborted) return
      pending.value = undefined
      done(res.job_id, res.review_version ?? 0)
    } catch (e) {
      if (life.signal.aborted) return
      if (e instanceof ApiError && [404, 409, 422].includes(e.code)) {
        pending.value = undefined
        if (e.code === 409 && conflict) conflict(message(e))
        else error.value = message(e)
      } else error.value = '提交结果尚未确认。' + message(e) + ' 请按原请求重试，勿刷新页面。'
    } finally {
      busy.value = false
    }
  }
  return { busy, error, pending, submit }
}

// A chain of one-shot timers means even a slow request cannot overlap its successor.
export function sequence() {
  let token: AbortController | undefined
  let timer: ReturnType<typeof setTimeout> | undefined
  function stop() {
    clearTimeout(timer)
    token?.abort()
  }
  function start(step: (signal: AbortSignal) => Promise<boolean>, fail: (e: unknown) => void) {
    stop()
    const { signal } = (token = new AbortController())
    async function tick() {
      if (signal.aborted) return
      try {
        if ((await step(signal)) && !signal.aborted)
          timer = setTimeout(tick, document.hidden ? 4000 : 1000)
      } catch (e) {
        if (!signal.aborted) fail(e)
      }
    }
    void tick()
  }
  return { start, stop }
}

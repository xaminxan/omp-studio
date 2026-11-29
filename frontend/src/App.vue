<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NButton,
  NConfigProvider,
  NForm,
  NFormItem,
  NInput,
  NMessageProvider,
  NModal,
  NSpace,
  NTag,
  darkTheme,
} from 'naive-ui'
import axios from 'axios'
import { useAuthStore } from './stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

const THEME_KEY = 'omp_studio_theme'
const queryTheme = computed(() =>
  route.query.theme === 'dark' || route.query.theme === 'light' ? route.query.theme : null,
)
const dark = ref((queryTheme.value ?? localStorage.getItem(THEME_KEY)) === 'dark')
const themeObj = computed(() => (dark.value ? darkTheme : null))

watch(
  queryTheme,
  (qt) => {
    if (qt) dark.value = qt === 'dark'
  },
  { immediate: true },
)

watch(
  dark,
  (v) => {
    document.documentElement.dataset.theme = v ? 'dark' : 'light'
    if (!queryTheme.value) localStorage.setItem(THEME_KEY, v ? 'dark' : 'light')
  },
  { immediate: true },
)

const isEmbed = computed(() => route.query.embed === '1' || window.self !== window.top)
const showTopbar = computed(() => route.name !== 'login' && auth.loggedIn && !isEmbed.value)

const pwModal = reactive({
  show: false,
  current: '',
  next: '',
  confirm: '',
  busy: false,
  err: '',
  okMsg: '',
})

onMounted(() => {
  if (auth.loggedIn) void auth.checkMe()
})

async function submitPassword() {
  pwModal.err = ''
  pwModal.okMsg = ''
  if (pwModal.next.length < 6) {
    pwModal.err = '新密码至少 6 位'
    return
  }
  if (pwModal.next !== pwModal.confirm) {
    pwModal.err = '两次输入的新密码不一致'
    return
  }
  pwModal.busy = true
  try {
    const r = await auth.setPassword(pwModal.next, pwModal.current)
    pwModal.okMsg = r.detail || '密码已保存'
    pwModal.current = ''
    pwModal.next = ''
    pwModal.confirm = ''
  } catch (e) {
    if (axios.isAxiosError(e)) {
      pwModal.err = (e.response?.data as { error?: string } | undefined)?.error || '修改失败'
    } else {
      pwModal.err = e instanceof Error ? e.message : String(e)
    }
  } finally {
    pwModal.busy = false
  }
}

function logout() {
  auth.logout()
  void router.replace({ name: 'login' })
}
</script>

<template>
  <NConfigProvider :theme="themeObj">
    <NMessageProvider>
      <div class="shell" :class="{ 'shell--embed': isEmbed }">
        <header v-if="showTopbar" class="topbar">
          <div class="brand">
            <span class="brand-dot" />
            <strong>OMP Studio</strong>
            <NTag size="tiny" type="info">独立编排台</NTag>
          </div>
          <NSpace align="center" :size="8">
            <NButton size="tiny" quaternary @click="dark = !dark">
              {{ dark ? '浅色' : '深色' }}
            </NButton>
            <NButton size="tiny" quaternary @click="pwModal.show = true">
              {{ auth.hasPassword ? '改密' : '设置密码' }}
            </NButton>
            <NButton size="tiny" quaternary @click="logout">退出</NButton>
          </NSpace>
        </header>

        <div class="shell-main">
          <router-view />
        </div>

        <NModal v-model:show="pwModal.show" preset="card" title="管理员密码设置" style="width: min(420px, 92vw)">
          <NForm label-placement="top" size="small" @submit.prevent="submitPassword">
            <NFormItem v-if="auth.hasPassword" label="当前密码">
              <NInput v-model:value="pwModal.current" type="password" show-password-on="click" />
            </NFormItem>
            <NFormItem label="新密码（至少 6 位）">
              <NInput v-model:value="pwModal.next" type="password" show-password-on="click" />
            </NFormItem>
            <NFormItem label="确认新密码">
              <NInput v-model:value="pwModal.confirm" type="password" show-password-on="click" />
            </NFormItem>
            <p v-if="pwModal.err" class="pw-err">{{ pwModal.err }}</p>
            <p v-if="pwModal.okMsg" class="pw-ok">{{ pwModal.okMsg }}</p>
            <NSpace justify="end">
              <NButton size="small" @click="pwModal.show = false">关闭</NButton>
              <NButton size="small" type="primary" :loading="pwModal.busy" attr-type="submit">保存密码</NButton>
            </NSpace>
          </NForm>
        </NModal>
      </div>
    </NMessageProvider>
  </NConfigProvider>
</template>

<style scoped>
.shell {
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--bg);
}
.topbar {
  flex: 0 0 48px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 20px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
}
.brand {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  color: var(--text);
}
.brand-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--brand);
}
.shell-main {
  flex: 1;
  min-height: 0;
}
.pw-err {
  margin: 0 0 10px;
  color: var(--err);
  font-size: 12px;
}
.pw-ok {
  margin: 0 0 10px;
  color: var(--ok);
  font-size: 12px;
}
</style>

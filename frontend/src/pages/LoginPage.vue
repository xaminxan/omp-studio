<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput, NRadioButton, NRadioGroup, useMessage } from 'naive-ui'
import axios from 'axios'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const router = useRouter()
const route = useRoute()
const message = useMessage()

const mode = ref<'password' | 'token'>('password')
const username = ref('admin')
const password = ref('')
const token = ref('')
const loading = ref(false)
const err = ref('')

onMounted(async () => {
  await auth.fetchStatus()
  if (!auth.hasPassword) mode.value = 'token'
})

async function submit() {
  err.value = ''
  loading.value = true
  try {
    if (mode.value === 'password') {
      if (!password.value) {
        err.value = '请输入密码'
        return
      }
      await auth.loginPassword(username.value.trim() || 'admin', password.value)
    } else {
      if (!token.value.trim()) {
        err.value = '请输入访问令牌'
        return
      }
      await auth.loginToken(token.value.trim())
    }
    message.success('登录成功')
    const next = typeof route.query.next === 'string' && route.query.next.startsWith('/') ? route.query.next : '/'
    await router.replace(next)
  } catch (e) {
    if (axios.isAxiosError(e)) {
      err.value = (e.response?.data as { error?: string } | undefined)?.error || '登录失败'
    } else {
      err.value = e instanceof Error ? e.message : String(e)
    }
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <main class="login-wrap">
    <NCard class="login-card" title="OMP Studio · 无人值守编排控制台">
      <p class="sub">独立运行于业务项目之外，管理所有 OMP 项目的建仓、拆卡、入队与启停。</p>

      <NAlert v-if="!auth.hasPassword" type="info" :bordered="false" class="hint">
        首次使用请先用服务端生成的初始令牌（<code>.studio-token</code>）登录，登录后可在右上角设置管理员密码。
      </NAlert>

      <NRadioGroup v-model:value="mode" size="small" class="mode-switch">
        <NRadioButton value="password">账号密码</NRadioButton>
        <NRadioButton value="token">访问令牌 (Token)</NRadioButton>
      </NRadioGroup>

      <NForm label-placement="top" @submit.prevent="submit">
        <template v-if="mode === 'password'">
          <NFormItem label="用户名">
            <NInput v-model:value="username" placeholder="admin" />
          </NFormItem>
          <NFormItem label="密码">
            <NInput v-model:value="password" type="password" show-password-on="click" placeholder="输入管理员密码" />
          </NFormItem>
        </template>
        <template v-else>
          <NFormItem label="访问令牌">
            <NInput v-model:value="token" type="password" show-password-on="click" placeholder="粘贴 omp_... 令牌" />
          </NFormItem>
        </template>

        <NAlert v-if="err" type="error" :bordered="false" class="err">{{ err }}</NAlert>

        <NButton type="primary" block :loading="loading" attr-type="submit">
          登录编排控制台
        </NButton>
      </NForm>
    </NCard>
  </main>
</template>

<style scoped>
.login-wrap {
  min-height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--bg);
}
.login-card {
  width: min(440px, 100%);
}
.sub {
  margin: 0 0 14px;
  color: var(--text-3);
  font-size: 13px;
}
.hint, .err {
  margin-bottom: 14px;
}
.mode-switch {
  margin-bottom: 14px;
}
</style>

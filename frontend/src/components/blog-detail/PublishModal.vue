<template>
  <div v-if="show" class="publish-modal-overlay" @click.self="$emit('close')">
    <div class="publish-modal">
      <div class="publish-modal-header">
        <h3>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="18" height="18" style="display: inline; vertical-align: middle; margin-right: 8px;">
            <path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"></path>
            <polyline points="16 6 12 2 8 6"></polyline>
            <line x1="12" x2="12" y1="2" y2="15"></line>
          </svg>
          发布到平台
        </h3>
        <button class="modal-close-btn" @click="$emit('close')">×</button>
      </div>

      <div class="publish-modal-body">
        <div class="form-group">
          <label>选择平台</label>
          <select :value="platform" @change="$emit('update:platform', ($event.target as HTMLSelectElement).value)" class="form-select">
            <option value="csdn">CSDN</option>
            <option value="zhihu">知乎</option>
            <option value="juejin">掘金</option>
            <option value="xiaohongshu">小红书</option>
          </select>
        </div>

        <div class="account-bind-card">
          <div>
            <div class="account-bind-title">账号绑定</div>
            <div class="account-bind-desc" :class="{ bound: accountStatus?.bound }">
              <template v-if="accountStatus?.bound">
                已绑定 {{ accountStatus.platform_name || platform }}，更新时间：{{ accountStatus.updated_at || '未知' }}
              </template>
              <template v-else>
                未绑定账号。绑定后可直接发布，不需要每次粘贴 Cookie。
              </template>
            </div>
          </div>
          <button
            class="bind-account-btn"
            :disabled="isPublishing || isBindingAccount"
            @click="$emit('bindAccount')"
          >
            {{ isBindingAccount ? '等待登录...' : (accountStatus?.bound ? '重新绑定' : '扫码绑定') }}
          </button>
        </div>

        <div class="form-group">
          <label>
            Cookie（备用）
            <a href="javascript:void(0)" class="help-link" @click="$emit('toggleHelp')">如何获取？</a>
          </label>
          <textarea
            :value="cookie"
            @input="$emit('update:cookie', ($event.target as HTMLTextAreaElement).value)"
            class="form-textarea"
            placeholder="直接粘贴浏览器复制的 Cookie，如：name=value; name2=value2; ..."
          ></textarea>
          <div class="cookie-warning">
            ⚠️ <strong>安全提示：</strong>优先建议使用扫码绑定。手动 Cookie 仅用于本次发布请求。
          </div>
        </div>

        <div v-if="showHelp" class="cookie-help">
          <strong>获取 Cookie 步骤：</strong><br>
          1. 在浏览器登录目标平台（如 CSDN）<br>
          2. 按 F12 打开开发者工具<br>
          3. 切换到 Application → Cookies<br>
          4. 选择对应域名，复制所有 Cookie<br>
          5. 或安装 "EditThisCookie" 扩展一键导出 JSON
        </div>

        <button
          v-if="!pendingJob"
          class="publish-submit-btn"
          :disabled="isPublishing"
          @click="$emit('publish')"
        >
          <span v-if="isPublishing" class="download-spinner"></span>
          <svg v-if="!isPublishing" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14" style="margin-right: 6px;">
            <path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"></path>
            <polyline points="16 6 12 2 8 6"></polyline>
            <line x1="12" x2="12" y1="2" y2="15"></line>
          </svg>
          {{ isPublishing ? '发布中...' : '立即发布' }}
        </button>

        <!-- 阶段 4：显式发布确认（未确认不会执行到平台） -->
        <div v-if="pendingJob" class="publish-confirm-card" data-testid="publish-confirm-card">
          <div class="publish-confirm-title">请确认发布到 {{ accountStatus?.platform_name || platform }}</div>
          <div class="publish-confirm-desc">将使用当前账号绑定的登录态发布文章，确认后才会真正执行。</div>
          <div class="publish-confirm-actions">
            <button
              class="publish-confirm-btn primary"
              :disabled="isConfirming"
              @click="$emit('confirm-publish', 'approve')"
            >
              {{ isConfirming ? '确认中...' : '确认发布' }}
            </button>
            <button
              class="publish-confirm-btn"
              :disabled="isConfirming"
              @click="$emit('confirm-publish', 'reject')"
            >
              取消
            </button>
          </div>
        </div>

        <div v-if="status.show" class="publish-status" :class="{ success: status.success }">
          {{ status.message }}
          <a v-if="status.url" :href="status.url" target="_blank" class="view-link">查看文章</a>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
interface PublishStatus {
  show: boolean
  success: boolean
  message: string
  url: string
}

interface PublishAccountStatus {
  platform: string
  platform_name: string
  bound: boolean
  account_id: string
  updated_at: string
}

interface PendingPublishJob {
  job_id: string
  status: string
  pending_confirmation_round?: number
}

interface Props {
  show?: boolean
  platform?: string
  cookie?: string
  isPublishing?: boolean
  isBindingAccount?: boolean
  accountStatus?: PublishAccountStatus | null
  status?: PublishStatus
  showHelp?: boolean
  pendingJob?: PendingPublishJob | null
  isConfirming?: boolean
}

defineProps<Props>()
defineEmits<{
  close: []
  'update:platform': [value: string]
  'update:cookie': [value: string]
  toggleHelp: []
  bindAccount: []
  publish: []
  'confirm-publish': [action: 'approve' | 'reject']
}>()
</script>

<style scoped>
.publish-modal-overlay {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  background: var(--color-bg-overlay, rgba(0,0,0,0.24));
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
  animation: fadeIn 0.2s ease;
}

@keyframes fadeIn {
  from { opacity: 0; }
  to { opacity: 1; }
}

.publish-modal {
  background: var(--color-bg-card, #fff); color: var(--color-text-primary, #0f1115);
  border: 1px solid var(--border);
  border-radius: 16px;
  width: 90%;
  max-width: 480px;
  box-shadow: var(--shadow-xl);
  animation: slideUp 0.3s ease;
}

@keyframes slideUp {
  from { opacity: 0; transform: translateY(20px); }
  to { opacity: 1; transform: translateY(0); }
}

.publish-modal-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 20px 24px;
  border-bottom: 1px solid var(--border);
}

.publish-modal-header h3 {
  margin: 0;
  font-size: 16px;
  color: var(--text);
}

.modal-close-btn {
  width: 32px;
  height: 32px;
  background: var(--color-muted, var(--surface));
  border: 1px solid var(--color-border, var(--border));
  border-radius: 8px;
  font-size: 20px;
  color: var(--text-muted);
  cursor: pointer;
  transition: all 0.2s;
}

.modal-close-btn:hover {
  background: var(--surface-hover);
  color: #ef4444;
}

.publish-modal-body {
  padding: 24px;
}

.form-group {
  margin-bottom: 16px;
}

.account-bind-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px;
  margin-bottom: 16px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--surface);
}

.account-bind-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
  margin-bottom: 4px;
}

.account-bind-desc {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
}

.account-bind-desc.bound {
  color: #10b981;
}

.bind-account-btn {
  flex-shrink: 0;
  padding: 8px 12px;
  border: none;
  border-radius: 8px;
  background: var(--color-primary, #4176e6);
  color: #fff;
  font-size: 12px;
  cursor: pointer;
  transition: all 0.2s;
}

.bind-account-btn:hover:not(:disabled) {
  transform: translateY(-1px);
  
}

.bind-account-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.form-group label {
  display: block;
  font-size: 13px;
  color: var(--text-secondary);
  margin-bottom: 8px;
}

.help-link {
  color: var(--primary);
  margin-left: 8px;
  text-decoration: none;
}

.help-link:hover {
  text-decoration: underline;
}

.form-select {
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 14px;
  background: var(--surface);
  color: var(--text);
  cursor: pointer;
}

.form-textarea {
  width: 100%;
  height: 120px;
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 12px;
  font-family: inherit;
  background: var(--surface);
  color: var(--text);
  resize: vertical;
}

.form-textarea::placeholder {
  color: var(--text-muted);
}

.cookie-warning {
  margin-top: 8px;
  padding: 10px 12px;
  background: rgba(245, 158, 11, 0.15);
  border: 1px solid rgba(245, 158, 11, 0.3);
  border-radius: 6px;
  font-size: 11px;
  color: var(--text-secondary);
}

.cookie-help {
  background: var(--surface);
  border-radius: 8px;
  padding: 12px;
  margin-bottom: 16px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.8;
}

.publish-submit-btn {
  width: 100%;
  padding: 12px;
  background: var(--color-primary, #4176e6);
  border: none;
  border-radius: 10px;
  color: white;
  font-size: 14px;
  font-weight: 500;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  transition: all 0.2s;
}

.publish-submit-btn:hover:not(:disabled) {
  transform: translateY(-2px);
  box-shadow: none;
}

.publish-submit-btn:disabled {
  opacity: 0.7;
  cursor: not-allowed;
}

.publish-confirm-card {
  margin-top: 16px;
  padding: 14px;
  background: var(--color-primary-light, #edf3fe);
  border: 1px solid rgba(65, 118, 230, 0.3);
  border-radius: var(--radius-lg, 10px);
}

.publish-confirm-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
  margin-bottom: 6px;
}

.publish-confirm-desc {
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.7;
  margin-bottom: 12px;
}

.publish-confirm-actions {
  display: flex;
  gap: 10px;
}

.publish-confirm-btn {
  flex: 1;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.2s;
}

.publish-confirm-btn.primary {
  background: var(--color-primary, #4176e6);
  border: none;
  color: var(--color-primary-foreground, #fff);
}
.publish-confirm-btn.primary:hover:not(:disabled) { filter: none; background: var(--color-primary-hover, #679efe); }

.publish-confirm-btn:hover:not(:disabled) {
  filter: brightness(1.08);
}

.publish-confirm-btn:disabled {
  opacity: 0.7;
  cursor: not-allowed;
}

.download-spinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(255, 255, 255, 0.3);
  border-top-color: #fff;
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
}

@keyframes spin {
  to { transform: rotate(360deg); }
}

.publish-status {
  margin-top: 12px;
  padding: 12px;
  background: var(--color-muted, var(--surface));
  border-radius: var(--radius-md, 8px);
  font-size: 13px;
  text-align: center;
  color: var(--color-text-secondary, var(--text-secondary));
}

.publish-status.success {
  background: rgba(34, 197, 94, 0.15);
  color: #16a34a;
}

.view-link {
  color: var(--primary);
  margin-left: 8px;
}
</style>

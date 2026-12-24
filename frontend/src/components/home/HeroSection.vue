<template>
  <section class="hero" aria-labelledby="hero-title">
    <div class="hero-brand">
      <span class="hero-mark" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3c2.5 3 4 6 4 9a4 4 0 0 1-8 0c0-3 1.5-6 4-9Z" />
          <path d="M12 14v7" />
        </svg>
      </span>
      <h1 id="hero-title" class="hero-title">开始写作</h1>
      <span class="hero-badge">vibe-blog</span>
    </div>
    <p class="hero-subtitle">描述你想写的主题，或从知识库中引用资料，生成一篇可发布的技术文章。</p>
  </section>
</template>

<style scoped>
.hero {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  padding: 8px 16px 20px;
}

.hero-brand {
  display: flex;
  align-items: center;
  gap: 10px;
}

.hero-mark {
  display: inline-flex;
  color: var(--color-text-primary);
}

.hero-title {
  margin: 0;
  font-size: clamp(26px, 3.2vw, 34px);
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--color-text-primary);
  line-height: 1.2;
}

.hero-badge {
  font-size: 11px;
  font-weight: 500;
  padding: 3px 8px;
  border-radius: 9999px;
  background: var(--color-primary-light);
  color: var(--color-primary);
  transform: translateY(1px);
}

.hero-subtitle {
  margin: 12px 0 0;
  max-width: 520px;
  font-size: 14px;
  line-height: 1.6;
  color: var(--color-text-tertiary);
}
</style>

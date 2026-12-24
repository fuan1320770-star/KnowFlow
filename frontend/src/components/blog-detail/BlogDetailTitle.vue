<template>
  <div class="title-section">
    <h1 class="blog-title">{{ title }}</h1>
    <p v-if="description" class="blog-description">{{ description }}</p>
  </div>
</template>

<script setup lang="ts">
interface Props {
  title?: string
  description?: string
}

defineProps<Props>()
</script>

<style scoped>
.title-section {
  margin-bottom: 20px;
}

.blog-title {
  font-size: 28px;
  font-weight: 600;
  letter-spacing: -0.015em;
  line-height: 1.3;
  margin-bottom: 8px;
  color: var(--color-text-primary);
}

.blog-description {
  font-size: 15px;
  line-height: 1.6;
  color: var(--color-text-secondary);
}

@media (max-width: 768px) {
  .blog-title {
    font-size: 22px;
  }
}
</style>

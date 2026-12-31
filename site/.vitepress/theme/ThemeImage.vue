<script setup lang="ts">
import { withBase } from "vitepress"
defineProps<{ name: string, alt: string }>()
</script>

<template>
  <p class="figure">
    <img v-for="theme in ['light', 'dark']" :key="theme" :class="theme" :alt="alt"
         :src="withBase(`/${name}-${theme}.svg`)">
  </p>
</template>

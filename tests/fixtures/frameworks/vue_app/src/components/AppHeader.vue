<script setup>
import BaseButton from "./BaseButton.vue";
</script>

<template>
  <header>
    <base-button class="menu-toggle" @click="$emit('menu')">
      <svg width="20" height="20" />
    </base-button>
  </header>
</template>

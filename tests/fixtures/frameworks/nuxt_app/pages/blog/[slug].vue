<script setup>
const route = useRoute();
useHead({ title: "" });
</script>

<template>
  <article>
    <h1>{{ route.params.slug }}</h1>
    <img class="cover" src="/cover.png" />
  </article>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue';

const props = defineProps<{ title: string; busy?: boolean }>();
const emit = defineEmits<{ dismiss: [] }>();
const dialog = ref<HTMLDialogElement | null>(null);
let previousFocus: HTMLElement | null = null;

onMounted(() => {
  previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  dialog.value?.showModal();
  dialog.value?.querySelector<HTMLElement>('[autofocus]')?.focus();
});

onBeforeUnmount(() => {
  dialog.value?.close();
  if (previousFocus?.isConnected) previousFocus.focus();
});

/** Allow Escape to close an idle dialog without submitting its action. */
function dismissDialog() {
  if (!props.busy) emit('dismiss');
}
</script>

<template>
  <dialog ref="dialog" aria-labelledby="dialog-title" @cancel.prevent="dismissDialog">
    <h2 id="dialog-title">{{ title }}</h2>
    <slot />
  </dialog>
</template>

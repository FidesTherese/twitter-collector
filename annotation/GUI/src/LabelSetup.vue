<script setup lang="ts">
import { ref } from 'vue';
import { datasets, titles } from './types';
import type { Dataset, Extraction } from './types';

const props = defineProps<{ extraction: Extraction; busy: boolean }>();
const emit = defineEmits<{ start: [labels: readonly string[], dataset: Dataset]; back: [] }>();
const labels = ref<string[]>([]);
const selected = ref<number | null>(null);
const draft = ref('');
const dataset = ref<Dataset | null>(null);
const problem = ref('');
const input = ref<HTMLInputElement | null>(null);
// Match Python str.strip() for label definition, rather than ECMAScript trim().
const pythonWhitespace = /^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;

/** Validate and add a draft label or replace the selected label in place.
 * @param index Selected zero-based position to rename, or null to append.
 */
function applyLabel(index: number | null) {
  if (props.busy) return;
  const label = draft.value.replace(pythonWhitespace, '');
  if (!label || /[\ud800-\udfff]/u.test(label)) {
    problem.value = 'Enter a nonblank Unicode label.';
  } else if (labels.value.some((existing, i) => i !== index && existing === label)) {
    problem.value = 'That label already exists.';
  } else {
    if (index === null) {
      selected.value = labels.value.length;
      labels.value.push(label);
    } else {
      labels.value[index] = label;
    }
    draft.value = '';
    problem.value = '';
  }
  input.value?.focus();
}

/** Add a label with Enter only after the input method has finished composing. */
function addLabelOnEnter(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229 || event.repeat || props.busy) return;
  event.preventDefault();
  applyLabel(null);
}

/** Remove the selected label, before the project's labels are locked. */
function removeLabel() {
  if (selected.value === null) return;
  labels.value.splice(selected.value, 1);
  selected.value = null;
  draft.value = '';
  problem.value = '';
}

/** Move the selected label one position, keeping it selected.
 * @param offset -1 for up or 1 for down.
 */
function moveLabel(offset: -1 | 1) {
  const from = selected.value;
  if (from === null) return;
  const to = from + offset;
  if (to < 0 || to >= labels.value.length) return;
  [labels.value[from], labels.value[to]] = [labels.value[to], labels.value[from]];
  selected.value = to;
}

/** Submit the draft only after a user chooses a dataset and defines a label. */
function startProject() {
  if (!props.busy && labels.value.length && dataset.value) emit('start', [...labels.value], dataset.value);
}
</script>

<template>
  <p class="lead">The extraction for <strong dir="auto">{{ extraction.account_name }}</strong> is ready.</p>
  <p>Define the labels in the order you want to use them. Labels are locked after you start. To use different labels later, create a new project.</p>
  <fieldset :disabled="busy" class="label-draft">
    <legend>Project labels</legend>
    <label for="label-order">Label order</label>
    <select id="label-order" v-model="selected" size="5" @change="draft = selected === null ? '' : labels[selected]; problem = ''">
      <option v-for="(label, index) in labels" :key="label" :value="index" dir="auto">{{ index + 1 }}. {{ label }}</option>
    </select>
    <label for="draft-label">Label text</label>
    <div class="actions">
      <input id="draft-label" ref="input" v-model="draft" type="text" dir="auto" :aria-invalid="!!problem" aria-describedby="draft-help"
        @input="problem = ''" @keydown.enter="addLabelOnEnter">
      <button type="button" @click="applyLabel(null)">Add</button>
      <button type="button" :disabled="selected === null" @click="applyLabel(selected)">Rename</button>
    </div>
    <p v-if="problem" role="alert" class="error-text">{{ problem }}</p>
    <p id="draft-help" class="muted">Select a label and enter new text to rename it.</p>
    <div class="actions">
      <button type="button" :disabled="selected === null" @click="removeLabel">Remove</button>
      <button type="button" :disabled="selected === null || selected === 0" @click="moveLabel(-1)">Move Up</button>
      <button type="button" :disabled="selected === null || selected === labels.length - 1" @click="moveLabel(1)">Move Down</button>
    </div>
  </fieldset>
  <fieldset :disabled="busy" class="dataset-choice">
    <legend>Start with</legend>
    <label v-for="choice in datasets" :key="choice">
      <input v-model="dataset" type="radio" :value="choice" name="initial-dataset">
      {{ titles[choice] }} ({{ extraction.counts[choice] }} records{{ extraction.counts[choice] === 0 ? ', empty' : '' }})
    </label>
  </fieldset>
  <div class="actions">
    <button type="button" :disabled="busy" @click="emit('back')">Back</button>
    <button type="button" class="primary" :disabled="busy || !labels.length || !dataset" @click="startProject">Start Annotation</button>
  </div>
</template>

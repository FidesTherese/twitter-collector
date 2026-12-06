<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { isEditor } from './keyboard';
import { datasets, titles } from './types';
import type { Command, Dataset, Preferences, WorkspaceState } from './types';

const props = defineProps<{ state: WorkspaceState; busy: boolean; recovery: boolean; preferences: Preferences }>();
const emit = defineEmits<{ command: [command: Command] }>();
const navigation = ref<HTMLElement | null>(null);
const textView = ref<HTMLElement | null>(null);
const dismissed = ref(new Set<Dataset>());
const progress = computed(() => props.state.progress[props.state.active_dataset]);
const opposite = computed<Dataset>(() => props.state.active_dataset === 'posts' ? 'replies' : 'posts');
const sourceFilename = computed(() => props.state.source_db.split(/[/\\]/).at(-1) || props.state.source_db);
const locked = computed(() => props.busy || props.recovery);
const noRecord = computed(() => locked.value || !props.state.record);
const actions = computed(() => [
  { kind: 'previous', text: 'Previous', keys: 'ArrowLeft', disabled: noRecord.value || !props.state.can_previous },
  { kind: 'skip', text: 'Skip', keys: 'Space', disabled: noRecord.value },
  { kind: 'next', text: 'Next', keys: 'ArrowRight', disabled: noRecord.value || !props.state.can_next },
  { kind: 'jump', text: 'Go to...', keys: 'Control+G', disabled: noRecord.value },
  { kind: 'clear', text: 'Clear Annotation', keys: undefined, disabled: noRecord.value || props.state.record?.state !== 'annotated' },
  { kind: 'undo', text: 'Undo', keys: 'Control+Z', disabled: locked.value || !props.state.can_undo },
] as const);

watch(() => [props.state.active_dataset, props.state.record?.index], () => {
  if (textView.value) textView.value.scrollTop = 0;
}, { flush: 'post' });
watch(() => props.state.progress, (counts) => {
  for (const dataset of datasets) {
    if (!counts[dataset].review_complete) dismissed.value.delete(dataset);
  }
});

/** Restore a stable keyboard location after Python acknowledges a command. */
function focusNavigation() {
  if (!isEditor(document.activeElement)) navigation.value?.focus();
}

defineExpose({ focusNavigation });

/** Close the file/session/view/help group and invoke the shared command.
 * @param event Click from a button inside the group.
 * @param command Shared action and its typed arguments.
 */
function chooseMenuAction(event: MouseEvent, command: Command) {
  if (event.currentTarget instanceof HTMLElement) {
    const group = event.currentTarget.closest('details');
    if (group) {
      group.open = false;
      group.querySelector('summary')?.focus();
    }
  }
  emit('command', command);
}

/** Close an open menu group when focus leaves it. */
function closeOnFocusLeave(event: FocusEvent) {
  const group = event.currentTarget;
  if (group instanceof HTMLDetailsElement && !(event.relatedTarget instanceof Node && group.contains(event.relatedTarget))) group.open = false;
}

/** Dismiss an open menu group with Escape and preserve the focus location. */
function dismissMenu(event: KeyboardEvent) {
  const group = event.currentTarget;
  if (group instanceof HTMLDetailsElement && group.open) {
    event.preventDefault();
    group.open = false;
    group.querySelector('summary')?.focus();
  }
}

/** Stop a held Enter from repeatedly activating a focused record button. */
function suppressRepeatedActivation(event: KeyboardEvent) {
  if (event.repeat && (event.key === 'Enter' || event.key === ' ') &&
      event.target instanceof HTMLElement && event.target.closest('button')) event.preventDefault();
}
</script>

<template>
  <main class="workspace">
    <nav class="menu-bar" aria-label="Application commands" @keydown="suppressRepeatedActivation">
      <details class="menu" @focusout="closeOnFocusLeave" @keydown.esc="dismissMenu">
        <summary>File</summary>
        <div class="menu-items">
          <button type="button" :disabled="locked" aria-keyshortcuts="Control+O" @click="chooseMenuAction($event, { kind: 'new' })">New / Open Database</button>
          <button type="button" :disabled="locked" @click="chooseMenuAction($event, { kind: 'resume' })">Resume Project</button>
          <button type="button" :disabled="busy" aria-keyshortcuts="Control+S" @click="chooseMenuAction($event, { kind: 'save' })">Save</button>
          <button type="button" :disabled="busy" aria-keyshortcuts="Control+Q" @click="chooseMenuAction($event, { kind: 'exit' })">Exit</button>
        </div>
      </details>
      <details class="menu" @focusout="closeOnFocusLeave" @keydown.esc="dismissMenu">
        <summary>Session</summary>
        <div class="menu-items">
          <button v-for="action in actions" :key="action.kind" type="button" :disabled="action.disabled"
            :aria-keyshortcuts="action.keys" @click="chooseMenuAction($event, { kind: action.kind })">{{ action.text }}</button>
        </div>
      </details>
      <details class="menu" @focusout="closeOnFocusLeave" @keydown.esc="dismissMenu">
        <summary>View</summary>
        <div class="menu-items">
          <button type="button" :disabled="busy" :aria-pressed="preferences.theme === 'light'" @click="chooseMenuAction($event, { kind: 'theme', theme: 'light' })">Light</button>
          <button type="button" :disabled="busy" :aria-pressed="preferences.theme === 'dark'" @click="chooseMenuAction($event, { kind: 'theme', theme: 'dark' })">Dark</button>
          <label class="font-setting" for="content-size">Content font size
            <select id="content-size" :value="preferences.font_size" :disabled="busy"
              @change="emit('command', { kind: 'font', size: Number(($event.target as HTMLSelectElement).value) })">
              <option v-for="size in 17" :key="size" :value="size + 11">{{ size + 11 }} px</option>
            </select>
          </label>
        </div>
      </details>
      <details class="menu" @focusout="closeOnFocusLeave" @keydown.esc="dismissMenu">
        <summary>Help</summary>
        <div class="menu-items">
          <button type="button" :disabled="busy" @click="chooseMenuAction($event, { kind: 'shortcuts' })">Keyboard Shortcuts</button>
          <button type="button" :disabled="busy" @click="chooseMenuAction($event, { kind: 'about' })">About</button>
        </div>
      </details>
      <span class="app-wordmark">Twitter Annotator</span>
    </nav>

    <header class="workspace-header">
      <div class="workspace-heading">
        <h1 dir="auto">{{ state.account_name }}</h1>
        <p class="muted source-name">Source: <bdi>{{ sourceFilename }}</bdi></p>
      </div>
      <div class="workspace-progress">
        <label for="annotation-progress"><strong>{{ titles[state.active_dataset] }}:</strong> {{ progress.annotated }} / {{ progress.eligible }} annotated</label>
        <progress id="annotation-progress" :value="progress.annotated" :max="Math.max(1, progress.eligible)" />
        <p class="muted">{{ progress.skipped }} skipped · {{ progress.invalid }} invalid</p>
      </div>
      <p class="visually-hidden" aria-live="polite" aria-atomic="true">{{ titles[state.active_dataset] }}: {{ progress.annotated }} of {{ progress.eligible }} annotated, {{ progress.skipped }} skipped, {{ progress.unreviewed }} unreviewed.</p>
    </header>

    <div class="workspace-body">
      <aside class="workspace-sidebar" aria-label="Datasets and label statistics">
        <h2>Datasets</h2>
        <button v-for="dataset in datasets" :key="dataset" class="dataset-button" type="button" :data-dataset="dataset"
          :aria-pressed="state.active_dataset === dataset" :disabled="locked || state.active_dataset === dataset"
          @click="emit('command', { kind: 'switch', dataset })">
          <strong>{{ titles[dataset] }}</strong>
          <span>{{ state.progress[dataset].annotated }} / {{ state.progress[dataset].eligible }} annotated</span>
        </button>
        <h2>Label statistics</h2>
        <dl class="counts">
          <template v-for="entry in progress.label_counts" :key="entry.label">
            <dt dir="auto">{{ entry.label }}</dt><dd>{{ entry.count }}</dd>
          </template>
        </dl>
        <dl class="counts other-counts">
          <dt>Skipped</dt><dd>{{ progress.skipped }}</dd>
          <dt>Invalid</dt><dd>{{ progress.invalid }}</dd>
          <dt>Unreviewed</dt><dd>{{ progress.unreviewed }}</dd>
        </dl>
      </aside>

      <section class="workspace-pane" aria-label="Record viewer" @keydown="suppressRepeatedActivation">
        <div class="record-heading">
          <h2 ref="navigation" tabindex="-1" data-navigation-focus>
            {{ state.record ? `${state.active_dataset === 'posts' ? 'Post' : 'Reply'} #${state.record.index + 1} / ${progress.total}` : 'No eligible records' }}
          </h2>
          <span v-if="state.record" class="record-state">
            {{ state.record.state === 'annotated' ? 'Annotated' : state.record.state === 'skipped' ? 'Skipped' : 'Unreviewed' }}
            <template v-if="state.record.label">: <bdi>{{ state.record.label }}</bdi></template>
          </span>
        </div>
        <div v-if="state.record">
          <section v-if="progress.review_complete && !dismissed.has(state.active_dataset)" class="notice" aria-label="Review complete">
            <p><strong>Review complete.</strong> {{ progress.annotated }} annotated, {{ progress.skipped }} skipped, {{ progress.invalid }} invalid.</p>
            <div class="actions">
              <button type="button" :disabled="locked" @click="emit('command', { kind: 'switch', dataset: opposite })">Switch to {{ titles[opposite] }}</button>
              <button type="button" :disabled="busy" @click="dismissed.add(state.active_dataset); focusNavigation()">Continue reviewing</button>
            </div>
          </section>
        </div>
        <template v-if="state.record">
          <pre ref="textView" class="record-text" tabindex="0" aria-label="Original record text" dir="auto">{{ state.record.text }}</pre>
          <p class="record-time"><strong>{{ state.active_dataset === 'posts' ? 'Published at' : 'Replied at' }}:</strong> <bdi>{{ state.record.timestamp }}</bdi></p>
          <section class="label-region" aria-label="Select label">
            <h3>Select label</h3>
            <div class="label-buttons">
              <button v-for="(label, index) in state.labels" :key="label" type="button" :disabled="locked"
                :aria-pressed="state.record.label === label" :aria-keyshortcuts="index < 9 ? String(index + 1) : undefined"
                @click="emit('command', { kind: 'label', label })">
                <kbd v-if="index < 9" aria-hidden="true">{{ index + 1 }}</kbd><bdi>{{ label }}</bdi>
              </button>
            </div>
          </section>
        </template>
        <div v-else class="empty-record">
          <p>{{ progress.total ? 'Every record in this dataset has missing or blank text.' : 'This dataset contains no records.' }}</p>
          <button type="button" :disabled="locked" @click="emit('command', { kind: 'switch', dataset: opposite })">Switch to {{ titles[opposite] }}</button>
        </div>
        <nav class="record-actions actions" aria-label="Record navigation and decisions">
          <button v-for="action in actions" :key="action.kind" type="button" :disabled="action.disabled" :aria-keyshortcuts="action.keys"
            @click="emit('command', { kind: action.kind })">{{ action.text }}</button>
        </nav>
      </section>
    </div>
  </main>
</template>

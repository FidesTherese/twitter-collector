<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue';
import { describeFailure, requireResult, waitForBridge } from './bridge';
import { readShortcut } from './keyboard';
import LabelSetup from './LabelSetup.vue';
import ModalDialog from './ModalDialog.vue';
import WorkspaceView from './WorkspaceView.vue';
import { datasets, titles } from './types';
import type {
  BridgeError, Command, DatabaseInspection, Dataset, DesktopApi, Extraction, MutationContext,
  Preferences, ProjectSummary, Result, WorkspaceState,
} from './types';

type Screen = 'welcome' | 'database' | 'labels' | 'resume' | 'workspace';
type Dialog = { kind: 'jump' | 'skip' | 'shortcuts' | 'about' } | { kind: 'overwrite'; path: string; reason: string };
const screen = ref<Screen>('welcome');
const setupTitles = { welcome: 'Twitter Annotator', database: 'Choose a database', labels: 'Set up labels', resume: 'Resume Project' };
const api = shallowRef<DesktopApi | null>(null);
const state = shallowRef<WorkspaceState | null>(null);
const projects = shallowRef<readonly ProjectSummary[]>([]);
const inspection = shallowRef<DatabaseInspection | null>(null);
const extraction = shallowRef<Extraction | null>(null);
const preferences = shallowRef<Preferences>({ theme: 'light', font_size: 16 });
const path = ref('');
const busy = ref('');
const problem = ref('');
const connectionError = ref('');
const preferenceWarning = ref('');
const repairNotice = ref('');
const recovery = ref(false);
const saveFailed = ref(false);
const dialog = ref<Dialog | null>(null);
const dialogError = ref('');
const jumpValue = ref('');
const heading = ref<HTMLElement | null>(null);
const databaseField = ref<HTMLInputElement | null>(null);
const jumpField = ref<HTMLInputElement | null>(null);
const workspace = ref<InstanceType<typeof WorkspaceView> | null>(null);
let composing = false;

const status = computed(() => {
  if (busy.value) return busy.value;
  if (recovery.value) return 'Recovery required';
  if (saveFailed.value) return 'Save failed';
  return state.value ? 'All changes saved' : '';
});
const datasetStatus = computed(() => {
  const current = state.value;
  if (!current) return '';
  const progress = current.progress[current.active_dataset];
  if (progress.eligible === 0) return 'No eligible records';
  return progress.review_complete ? 'Review complete' : 'Session active';
});
const dialogTitle = computed(() => {
  switch (dialog.value?.kind) {
    case 'jump': return 'Go to record';
    case 'skip': return 'Skip labeled record?';
    case 'overwrite': return 'Replace saved extraction?';
    case 'shortcuts': return 'Keyboard shortcuts';
    case 'about': return 'About Twitter Annotator';
    default: return '';
  }
});
const shortcuts = [
  ['1–9', 'Assign one of the first nine labels'], ['Left / Right', 'Move to the previous or next eligible record'],
  ['Space', 'Skip the current record'], ['Ctrl+Z', 'Undo the last decision in this dataset'],
  ['Ctrl+G', 'Go to a raw record number'], ['Ctrl+O', 'Start a new project'], ['Ctrl+S', 'Save or repair the result'],
  ['Ctrl+Q', 'Exit safely'], ['Tab / Shift+Tab', 'Move keyboard focus'], ['Enter / Escape', 'Activate the focused control or dismiss a dialog'],
];

/** Connect to the desktop and load optional appearance settings. */
async function connectDesktop() {
  if (busy.value) return;
  busy.value = 'Connecting to Twitter Annotator...';
  connectionError.value = '';
  try {
    const desktop = await waitForBridge();
    try {
      preferences.value = await requireResult(desktop.get_preferences());
    } catch (error) {
      preferenceWarning.value = `Using default preferences. ${describeFailure(error).message}`;
    }
    api.value = desktop;
  } catch (error) {
    connectionError.value = error instanceof Error ? error.message : 'The desktop connection did not start.';
  } finally {
    busy.value = '';
  }
}

/** Run one call at a time; a stale action refreshes the display but is never retried.
 * @param message English status text while the call is pending.
 * @param task Operation using the connected desktop API, returning typed data.
 * @returns Result envelope, or undefined if a conflicting call was already pending.
 */
async function runDesktop<T>(message: string, task: (desktop: DesktopApi) => Promise<T>): Promise<Result<T> | undefined> {
  const desktop = api.value;
  if (!desktop || busy.value) return;
  busy.value = message;
  problem.value = '';
  repairNotice.value = '';
  try {
    return { ok: true, data: await task(desktop) };
  } catch (error) {
    const failure = describeFailure(error);
    if (failure.code === 'STALE_REVISION' && state.value) {
      try {
        adoptWorkspace(await requireResult(desktop.get_state()));
      } catch {
        return { ok: false, error: { ...failure, message: `${failure.message} Refresh failed. Choose Save before editing again.` } };
      }
    }
    return { ok: false, error: failure };
  } finally {
    busy.value = '';
  }
}

/** Show a safe error and distinguish a failed write from pending repair. */
function showFailure(error: BridgeError, saving = false) {
  problem.value = error.message;
  if (error.code === 'RECOVERY_REQUIRED' && state.value) recovery.value = true;
  if (saving && error.code === 'IO_ERROR') saveFailed.value = true;
}

/** Render the authoritative bridge snapshot without changing record fields locally. */
function adoptWorkspace(workspaceState: WorkspaceState) {
  state.value = workspaceState;
  saveFailed.value = false;
  recovery.value = workspaceState.save_status === 'recovery_required';
}

/** Move to a setup screen and give its heading keyboard focus. */
async function showSetup(next: Exclude<Screen, 'workspace'>) {
  screen.value = next;
  problem.value = '';
  await nextTick();
  if (next === 'database') databaseField.value?.focus();
  else heading.value?.focus();
}

/** Show a newly created or resumed project at the cursor returned by Python. */
async function openWorkspace(workspaceState: WorkspaceState) {
  adoptWorkspace(workspaceState);
  screen.value = 'workspace';
  extraction.value = null;
  await nextTick();
  workspace.value?.focusNavigation();
}

/** Close the active project before making another project visible. */
async function leaveWorkspace(): Promise<boolean> {
  const current = state.value;
  if (!current) return true;
  const result = await runDesktop('Saving...', (desktop) => requireResult(desktop.close_project(current.project_id)));
  if (!result?.ok) {
    if (result) showFailure(result.error, true);
    return false;
  }
  state.value = null;
  saveFailed.value = false;
  recovery.value = false;
  return true;
}

/** Open the native picker without discarding a path if the user cancels it. */
async function browseDatabase() {
  const result = await runDesktop('Choosing a database...', (desktop) => requireResult(desktop.pick_database()));
  if (result?.ok && result.data !== null) {
    path.value = result.data;
    inspection.value = null;
  } else if (result && !result.ok) showFailure(result.error);
  await nextTick();
  databaseField.value?.focus();
}

/** Validate and publish snapshots, asking for confirmation only if required.
 * @param confirmed The inspected path whose safe overwrite was approved, or undefined for first submission.
 */
async function submitDatabase(confirmed?: string) {
  const enteredPath = path.value;
  const result = await runDesktop(confirmed ? 'Extracting both datasets...' : 'Checking database...', async (desktop) => {
    if (confirmed) return requireResult(desktop.extract_database(confirmed, true));
    inspection.value = null;
    const inspected = await requireResult(desktop.inspect_database(enteredPath));
    inspection.value = inspected;
    busy.value = 'Extracting both datasets...';
    return requireResult(desktop.extract_database(inspected.path, false));
  });
  if (result?.ok) {
    extraction.value = result.data;
    await showSetup('labels');
  } else if (result) {
    if (result.error.code === 'EXTRACTION_CONFLICT' && result.error.retryable && inspection.value) {
      dialog.value = { kind: 'overwrite', path: inspection.value.path, reason: result.error.message };
    } else {
      showFailure(result.error);
      await nextTick();
      databaseField.value?.focus();
    }
  }
}

/** Create a project using the latest token, locked labels, and explicit dataset. */
async function startProject(labels: readonly string[], dataset: Dataset) {
  const token = extraction.value?.token;
  if (!token) return;
  const result = await runDesktop('Creating the project...', (desktop) => requireResult(desktop.create_project(token, labels, dataset)));
  if (result?.ok) await openWorkspace(result.data);
  else if (result) showFailure(result.error);
}

/** Load project summaries without silently excluding unavailable sessions. */
async function refreshProjects() {
  const result = await runDesktop('Reading saved projects...', (desktop) => requireResult(desktop.list_projects()));
  if (result?.ok) projects.value = result.data;
  else if (result) showFailure(result.error);
}

/** Ask Python to validate and reconcile the selected project before opening it. */
async function resumeProject(projectId: string) {
  const result = await runDesktop('Checking the saved project...', (desktop) => requireResult(desktop.resume_project(projectId)));
  if (result?.ok) await openWorkspace(result.data);
  else if (result) showFailure(result.error);
}

/** Copy the observed revision, active dataset and raw cursor into a command. */
function makeContext(current: WorkspaceState): MutationContext {
  return { project_id: current.project_id, revision: current.revision, dataset: current.active_dataset, index: current.record?.index ?? null };
}

/** Send one workspace action and restore focus only after its save is confirmed.
 * @param request Typed bridge call returning the new workspace result.
 * @param jump Whether a rejected raw index should remain in the Go to dialog.
 */
async function changeWorkspace(request: (desktop: DesktopApi) => Promise<Result<WorkspaceState>>, jump = false) {
  const result = await runDesktop('Saving...', (desktop) => requireResult(request(desktop)));
  if (result?.ok) {
    if (jump) dialog.value = null;
    adoptWorkspace(result.data);
    await nextTick();
    workspace.value?.focusNavigation();
  } else if (result) {
    if (jump && result.error.code === 'INVALID_INDEX') {
      dialogError.value = result.error.message;
      await nextTick();
      jumpField.value?.focus();
    } else {
      if (jump) dialog.value = null;
      showFailure(result.error, true);
    }
  }
}

/** Convert the entered one-based record number into an exact raw index. */
async function jumpToRecord() {
  const current = state.value;
  if (!current || busy.value || recovery.value) return;
  const number = Number(jumpValue.value);
  const limit = current.progress[current.active_dataset].total;
  if (!/^\d+$/.test(jumpValue.value.trim()) || !Number.isSafeInteger(number) || number < 1 || number > limit) {
    dialogError.value = `Enter a whole number from 1 to ${limit}.`;
    jumpField.value?.focus();
    return;
  }
  dialogError.value = '';
  await changeWorkspace((desktop) => desktop.jump(makeContext(current), number - 1), true);
}

/** Skip a labeled record only after the user accepts the label removal. */
async function confirmSkip() {
  const current = state.value;
  if (!current || busy.value || recovery.value) return;
  dialog.value = null;
  await changeWorkspace((desktop) => desktop.skip(makeContext(current), true));
}

/** Accept the currently shown overwrite only; Python will check again before publishing. */
async function confirmOverwrite() {
  if (dialog.value?.kind !== 'overwrite' || busy.value) return;
  const confirmedPath = dialog.value.path;
  dialog.value = null;
  await submitDatabase(confirmedPath);
}

/** Save or repair results from the active project, even after a stale command. */
async function saveWorkspace() {
  const current = state.value;
  if (current) await changeWorkspace((desktop) => desktop.save_project(current.project_id));
}

/** Persist presentation settings without changing decisions or stored project state. */
async function updatePreferences(next: Preferences) {
  const result = await runDesktop('Saving preferences...', (desktop) => requireResult(desktop.set_preferences(next.theme, next.font_size)));
  if (result?.ok) {
    preferences.value = result.data;
    preferenceWarning.value = '';
  } else if (result) {
    // Keep the user's in-app setting but warn that the next launch may not restore it.
    preferences.value = next;
    preferenceWarning.value = result.error.message;
  }
}

/** Check the same availability conditions for buttons and shortcuts. */
function isAvailable(command: Command): boolean {
  if (!api.value || busy.value || dialog.value) return false;
  const current = state.value;
  if (command.kind === 'exit') return true;
  if (command.kind === 'new' || command.kind === 'resume') return !recovery.value;
  if (!current) return false;
  if (['save', 'theme', 'font', 'shortcuts', 'about'].includes(command.kind)) return true;
  if (recovery.value) return false;
  switch (command.kind) {
    case 'switch': return command.dataset !== current.active_dataset;
    case 'previous': return current.can_previous;
    case 'next': return current.can_next;
    case 'undo': return current.can_undo;
    case 'clear': return current.record?.state === 'annotated';
    case 'label': return current.record !== null && current.labels.includes(command.label);
    case 'skip': case 'jump': return current.record !== null;
    default: return false;
  }
}

/** Dispatch the same action regardless of whether it came from a button or key. */
async function dispatch(command: Command) {
  if (!isAvailable(command)) return;
  const current = state.value;
  switch (command.kind) {
    case 'new':
      if (screen.value === 'database') {
        databaseField.value?.focus();
      } else if (await leaveWorkspace()) {
        path.value = '';
        inspection.value = null;
        extraction.value = null;
        await showSetup('database');
      }
      return;
    case 'resume':
      if (await leaveWorkspace()) {
        projects.value = [];
        await showSetup('resume');
        await refreshProjects();
      }
      return;
    case 'exit': {
      const result = await runDesktop('Closing Twitter Annotator...', (desktop) => requireResult(desktop.request_exit()));
      if (result && !result.ok) showFailure(result.error, true);
      return;
    }
    case 'save': await saveWorkspace(); return;
    case 'theme': await updatePreferences({ ...preferences.value, theme: command.theme }); return;
    case 'font': await updatePreferences({ ...preferences.value, font_size: command.size }); return;
    case 'shortcuts': case 'about': dialog.value = { kind: command.kind }; return;
  }
  if (!current) return;
  const context = makeContext(current);
  switch (command.kind) {
    case 'label': await changeWorkspace((desktop) => desktop.annotate(context, command.label)); break;
    case 'next': case 'previous': {
      const direction = command.kind;
      await changeWorkspace((desktop) => desktop.navigate(context, direction));
      break;
    }
    case 'skip':
      if (current.record?.state === 'annotated') dialog.value = { kind: 'skip' };
      else await changeWorkspace((desktop) => desktop.skip(context, false));
      break;
    case 'jump':
      jumpValue.value = '';
      dialogError.value = '';
      dialog.value = { kind: 'jump' };
      break;
    case 'clear': await changeWorkspace((desktop) => desktop.clear_annotation(context)); break;
    case 'undo': await changeWorkspace((desktop) => desktop.undo(context)); break;
    case 'switch': await changeWorkspace((desktop) => desktop.switch_dataset(context, command.dataset)); break;
  }
}

/** Apply only a relevant, available shortcut and leave other native keys alone. */
function onKeyDown(event: KeyboardEvent) {
  if (composing) return;
  const command = readShortcut(event, state.value);
  if (!command || !isAvailable(command)) return;
  event.preventDefault();
  void dispatch(command);
}

/** Remember IME composition even when a platform event lacks isComposing. */
function onCompositionStart() { composing = true; }
/** Stop suppressing shortcuts after the editor finishes composition. */
function onCompositionEnd() { composing = false; }

/** Display a local advisory without adding transport fields to WorkspaceState. */
function onExportsRepaired(event: Event) {
  if (event instanceof CustomEvent && Array.isArray(event.detail) && event.detail.every((name: unknown) => typeof name === 'string')) {
    repairNotice.value = `Repaired result: ${event.detail.join(', ')}.`;
  }
}

/** Prevent file drops from navigating away from the trusted local application. */
function preventFileNavigation(event: DragEvent) { event.preventDefault(); }

onMounted(() => {
  window.addEventListener('keydown', onKeyDown);
  window.addEventListener('compositionstart', onCompositionStart);
  window.addEventListener('compositionend', onCompositionEnd);
  window.addEventListener('annotation-export-repaired', onExportsRepaired);
  window.addEventListener('dragover', preventFileNavigation);
  window.addEventListener('drop', preventFileNavigation);
  void connectDesktop();
});
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeyDown);
  window.removeEventListener('compositionstart', onCompositionStart);
  window.removeEventListener('compositionend', onCompositionEnd);
  window.removeEventListener('annotation-export-repaired', onExportsRepaired);
  window.removeEventListener('dragover', preventFileNavigation);
  window.removeEventListener('drop', preventFileNavigation);
});
</script>

<template>
  <div class="desktop" :data-theme="preferences.theme" :style="{ '--record-size': `${preferences.font_size}px` }">
    <WorkspaceView v-if="screen === 'workspace' && state" ref="workspace" :state="state" :busy="!!busy"
      :recovery="recovery" :preferences="preferences" @command="dispatch" />
    <main v-else class="setup">
      <section class="setup-panel">
        <p v-if="screen !== 'welcome'" class="setup-brand">Twitter Annotator</p>
        <h1 ref="heading" tabindex="-1">{{ screen === 'workspace' ? 'Twitter Annotator' : setupTitles[screen] }}</h1>
        <template v-if="screen === 'welcome'">
          <p class="lead">Create or resume a local project to label posts and replies. No sign-in or internet connection is needed.</p>
          <p v-if="connectionError" class="error-text" role="alert">{{ connectionError }}</p>
          <div class="actions welcome-actions">
            <button v-if="connectionError" type="button" @click="connectDesktop">Retry connection</button>
            <button type="button" class="primary" :disabled="!api || !!busy" @click="dispatch({ kind: 'new' })">New Annotation Project</button>
            <button type="button" :disabled="!api || !!busy" @click="dispatch({ kind: 'resume' })">Resume Project</button>
            <button type="button" :disabled="!api || !!busy" @click="dispatch({ kind: 'exit' })">Exit</button>
          </div>
        </template>
        <template v-else-if="screen === 'database'">
          <p>Select a local SQLite <code>.db</code> file. Twitter Annotator reads both tables and leaves the original database unchanged.</p>
          <form @submit.prevent="submitDatabase()">
            <label for="database-path">Database path</label>
            <div class="actions">
              <input id="database-path" ref="databaseField" v-model="path" type="text" :disabled="!!busy" :aria-invalid="!!problem"
                :aria-describedby="problem ? 'setup-error' : undefined" @input="inspection = null; problem = ''">
              <button type="button" :disabled="!!busy" @click="browseDatabase">Browse...</button>
            </div>
            <p v-if="inspection" class="muted"><bdi>{{ inspection.account_name }}</bdi>: {{ inspection.counts.posts }} posts and {{ inspection.counts.replies }} replies.</p>
            <p v-if="problem" id="setup-error" class="error-text" role="alert">{{ problem }}</p>
            <div class="actions setup-buttons">
              <button type="button" :disabled="!!busy" @click="showSetup('welcome')">Back</button>
              <button type="submit" class="primary" :disabled="!!busy || !path.trim()">Continue</button>
            </div>
          </form>
        </template>
        <LabelSetup v-else-if="screen === 'labels' && extraction" :extraction="extraction" :busy="!!busy"
          @start="startProject" @back="extraction = null; showSetup('database')" />
        <template v-else-if="screen === 'resume'">
          <p>Open a saved project without choosing its database or labels again.</p>
          <p v-if="!busy && !projects.length && !problem" class="muted">No saved annotation projects yet.</p>
          <ul class="project-list" aria-label="Saved projects">
            <li v-for="project in projects" :key="project.project_id">
              <h2 dir="auto">{{ project.account_name || `Project ${project.project_id}` }}</h2>
              <p v-if="project.labels" class="project-labels">Labels: <bdi v-for="(label, index) in project.labels" :key="label">{{ index > 0 ? ', ' : '' }}{{ label }}</bdi></p>
              <p v-if="project.updated_at" class="muted">Updated: <time :datetime="project.updated_at">{{ project.updated_at.replace('T', ' ').replace(/(?:\.\d+)?Z$/, ' UTC') }}</time></p>
              <p v-for="dataset in (project.progress ? datasets : [])" :key="dataset" class="muted">
                {{ titles[dataset] }}: {{ project.progress?.[dataset].annotated }} / {{ project.progress?.[dataset].eligible }} annotated,
                {{ project.progress?.[dataset].skipped }} skipped
              </p>
              <p v-if="project.reason" class="error-text">Unavailable: {{ project.reason }}</p>
              <button v-if="project.status === 'available'" type="button" :disabled="!!busy" @click="resumeProject(project.project_id)">Open project</button>
            </li>
          </ul>
          <div class="actions">
            <button type="button" :disabled="!!busy" @click="showSetup('welcome')">Back</button>
            <button type="button" :disabled="!!busy" @click="refreshProjects">Refresh List</button>
          </div>
        </template>
        <p v-if="screen !== 'database' && problem" class="error-text" role="alert">{{ problem }}</p>
        <progress v-if="busy" class="setup-progress" :aria-label="busy" />
      </section>
    </main>

    <footer class="status-bar" aria-label="Application status">
      <p v-if="screen === 'workspace' && problem" class="error-text" role="alert">{{ problem }}</p>
      <p v-if="preferenceWarning" class="warning-text" role="status">{{ preferenceWarning }}</p>
      <p v-if="repairNotice" class="notice-text" role="status">{{ repairNotice }}</p>
      <div class="status-row">
        <strong role="status" aria-atomic="true">{{ status }}</strong>
        <button v-if="recovery" type="button" :disabled="!!busy" @click="dispatch({ kind: 'save' })">Retry Save</button>
        <span v-if="datasetStatus" class="dataset-status">{{ datasetStatus }}</span>
      </div>
    </footer>

    <ModalDialog v-if="dialog" :title="dialogTitle" :busy="!!busy" @dismiss="dialog = null">
      <form v-if="dialog.kind === 'jump'" @submit.prevent="jumpToRecord">
        <p>Enter a raw record number. Records with missing or blank text cannot be opened.</p>
        <label for="jump-number">Record number</label>
        <input id="jump-number" ref="jumpField" v-model="jumpValue" type="text" inputmode="numeric" autofocus :disabled="!!busy"
          :aria-invalid="!!dialogError" :aria-describedby="dialogError ? 'jump-error' : undefined" @input="dialogError = ''">
        <p v-if="dialogError" id="jump-error" class="error-text" role="alert">{{ dialogError }}</p>
        <p v-if="busy" role="status">{{ busy }}</p>
        <div class="actions">
          <button type="button" :disabled="!!busy" @click="dialog = null">Cancel</button>
          <button type="submit" class="primary" :disabled="!!busy">Go to record</button>
        </div>
      </form>
      <template v-else-if="dialog.kind === 'skip'">
        <p>Skipping removes this record's current label. You can undo this decision.</p>
        <div class="actions">
          <button type="button" autofocus @click="dialog = null">Cancel</button>
          <button type="button" class="primary" @click="confirmSkip">Skip and remove label</button>
        </div>
      </template>
      <template v-else-if="dialog.kind === 'overwrite'">
        <p>{{ dialog.reason }}</p>
        <div class="actions">
          <button type="button" autofocus @click="dialog = null">Cancel</button>
          <button type="button" class="primary" @click="confirmOverwrite">Replace extraction</button>
        </div>
      </template>
      <template v-else>
        <dl v-if="dialog.kind === 'shortcuts'" class="shortcut-list">
          <template v-for="[keys, purpose] in shortcuts" :key="keys"><dt><kbd>{{ keys }}</kbd></dt><dd>{{ purpose }}</dd></template>
        </dl>
        <p v-else>Twitter Annotator 1.0. A local, single-label workspace for reviewing archived posts and replies. Snapshots, projects and results stay on this computer.</p>
        <button type="button" autofocus @click="dialog = null">Close</button>
      </template>
    </ModalDialog>
  </div>
</template>

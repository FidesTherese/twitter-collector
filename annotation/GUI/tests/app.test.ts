import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import contract from '../../tests/bridge-workspace.json';
import App from '../src/App.vue';
import { waitForBridge } from '../src/bridge';
import type { DesktopApi, Progress, Result, WorkspaceState } from '../src/types';

const labels = ['Good', 'Neutral', '<b>not markup</b>', 'D', 'E', 'F', 'G', 'H', 'I', 'Tenth'];
const rawText = '  こんにちは 🐈\nhttps://example.org <img src="remote" />  ';

/** Return a complete bridge fixture with raw indices 0 and 2 eligible in Posts. */
function workspace(index = 0, revision = 0, annotated = 0): WorkspaceState {
  const progress: Progress = {
    total: 3, eligible: 2, annotated, invalid: 1, skipped: 0, unreviewed: 2 - annotated,
    review_complete: annotated === 2, label_counts: labels.map((label, i) => ({ label, count: i === 0 ? annotated : 0 })),
  };
  return {
    project_id: '64b29f55-57a9-4940-b3a7-afb40e336f40', account_name: 'Example',
    source_db: 'C:\\archives\\Example.db', active_dataset: 'posts', labels, revision,
    record: { index, text: index === 0 ? rawText : 'Other post', timestamp: ' raw time ', state: 'unreviewed', label: null },
    can_previous: index !== 0, can_next: index === 0, can_undo: annotated > 0, save_status: 'saved',
    progress: { posts: progress, replies: { total: 0, eligible: 0, invalid: 0, annotated: 0, skipped: 0,
      unreviewed: 0, review_complete: true, label_counts: labels.map((label) => ({ label, count: 0 })) } },
  };
}

/** Wrap a typed fixture value in the desktop success envelope. */
function ok<T>(data: T): Result<T> {
  return { ok: true, data };
}

/** Simulate the transport only; Vue screens, commands and validation run as shipped. */
function installBridge() {
  const initial = workspace();
  const next = workspace(2, 1, 1);
  const counts = { posts: 3, replies: 0 };
  const api = {
    pick_database: vi.fn<DesktopApi['pick_database']>().mockResolvedValue(ok(null)),
    inspect_database: vi.fn<DesktopApi['inspect_database']>().mockResolvedValue(ok({ account_name: 'Example', path: initial.source_db, counts })),
    extract_database: vi.fn<DesktopApi['extract_database']>().mockResolvedValue(ok({ account_name: 'Example', counts, token: 'extraction' })),
    create_project: vi.fn<DesktopApi['create_project']>().mockResolvedValue(ok(initial)),
    list_projects: vi.fn<DesktopApi['list_projects']>().mockResolvedValue(ok([
      { project_id: initial.project_id, status: 'available', account_name: 'Example', updated_at: '2026-01-01T10:00:00Z', labels, progress: initial.progress, reason: null },
      { project_id: 'unavailable-id', status: 'unavailable', account_name: null, updated_at: null, labels: null, reason: 'Snapshot is missing.' },
    ])),
    resume_project: vi.fn<DesktopApi['resume_project']>().mockResolvedValue(ok(initial)),
    get_state: vi.fn<DesktopApi['get_state']>().mockResolvedValue(ok(next)),
    annotate: vi.fn<DesktopApi['annotate']>().mockResolvedValue(ok(next)),
    skip: vi.fn<DesktopApi['skip']>().mockResolvedValue(ok(next)),
    navigate: vi.fn<DesktopApi['navigate']>().mockResolvedValue(ok(next)),
    jump: vi.fn<DesktopApi['jump']>().mockResolvedValue(ok(next)),
    undo: vi.fn<DesktopApi['undo']>().mockResolvedValue(ok(initial)),
    clear_annotation: vi.fn<DesktopApi['clear_annotation']>().mockResolvedValue(ok(initial)),
    switch_dataset: vi.fn<DesktopApi['switch_dataset']>().mockResolvedValue(ok({ ...initial, active_dataset: 'replies', record: null,
      revision: 1, can_previous: false, can_next: false })),
    save_project: vi.fn<DesktopApi['save_project']>().mockResolvedValue(ok(next)),
    close_project: vi.fn<DesktopApi['close_project']>().mockResolvedValue(ok(null)),
    get_preferences: vi.fn<DesktopApi['get_preferences']>().mockResolvedValue(ok({ theme: 'light', font_size: 16 })),
    set_preferences: vi.fn<DesktopApi['set_preferences']>().mockImplementation(async (theme, font_size) => ok({ theme, font_size })),
    request_exit: vi.fn<DesktopApi['request_exit']>().mockResolvedValue(ok(null)),
  } satisfies DesktopApi;
  window.pywebview = { api };
  return api;
}

let mounted: ReturnType<typeof mount> | undefined;

/** Mount the real application to a document so focus and keyboard events work. */
async function openApp() {
  const api = installBridge();
  const app = mount(App, { attachTo: document.body });
  mounted = app;
  await flushPromises();

  async function clickButton(text: string) {
    const button = app.findAll('button').find((item) => item.text() === text);
    if (!button) throw new Error(`No button named ${text}`);
    await button.trigger('click');
    await flushPromises();
  }

  async function resume() {
    await clickButton('Resume Project');
    expect(app.text()).toContain('Snapshot is missing.');
    await clickButton('Open project');
  }

  return { app, api, clickButton, resume };
}

/** Dispatch a cancelable keyboard event as if it originated in the embedded view. */
function press(key: string, options: KeyboardEventInit = {}, target: EventTarget = document.body) {
  const event = new KeyboardEvent('keydown', { key, cancelable: true, bubbles: true, ...options });
  target.dispatchEvent(event);
  return event;
}

beforeAll(() => {
  // JSDOM has the dialog element but does not open it. Browser focus containment
  // belongs to the native WebView; component tests exercise the app's handlers.
  if (!HTMLDialogElement.prototype.showModal) {
    Object.defineProperties(HTMLDialogElement.prototype, {
      showModal: { value(this: HTMLDialogElement) { this.open = true; } },
      close: { value(this: HTMLDialogElement) { this.open = false; } },
    });
  }
});

afterEach(() => {
  mounted?.unmount();
  mounted = undefined;
  delete window.pywebview;
  vi.useRealTimers();
});

describe('native bridge', () => {
  it('waits for pywebviewready and diagnoses a missing desktop bridge', async () => {
    const connecting = waitForBridge(500);
    const api = installBridge();
    window.dispatchEvent(new Event('pywebviewready'));
    await expect(connecting).resolves.toBe(api);
    delete window.pywebview;
    await expect(waitForBridge(5)).rejects.toThrow('desktop');
  });
});

describe('annotation workspace', () => {
  it('renders the shared Python bridge response for the reply dataset', async () => {
    const { app, api, resume } = await openApp();
    const data = contract.data;
    if (!contract.ok || data.active_dataset !== 'replies' || data.record.state !== 'unreviewed' || data.save_status !== 'saved') {
      throw new Error('The shared fixture must describe a saved workspace showing an unreviewed reply');
    }
    const state: WorkspaceState = {
      ...data,
      active_dataset: data.active_dataset,
      save_status: data.save_status,
      record: { ...data.record, state: data.record.state },
    };
    api.resume_project.mockResolvedValueOnce(ok(state));
    await resume();
    expect(app.get('[data-navigation-focus]').text()).toBe('Reply #1 / 1');
    expect(app.get('.record-text').text()).toBe('Reply');
    expect(app.get('.record-time').text()).toContain('Replied at: reply time');
    expect(app.get('button[data-dataset="posts"]').text()).toContain('0 / 0 annotated');
  });

  it('waits for the save, renders text literally and makes all ten labels accessible', async () => {
    const { app, api, resume, clickButton } = await openApp();
    await resume();
    expect(app.get('.record-text').element.textContent).toBe(rawText);
    expect(app.find('.record-text a').exists()).toBe(false);
    expect(app.find('.record-text img').exists()).toBe(false);
    expect(app.text()).toContain('<b>not markup</b>');
    let finish: (value: Result<WorkspaceState>) => void = () => { throw new Error('No save started'); };
    api.annotate.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await clickButton('Tenth');
    expect(app.get('.record-text').element.textContent).toBe(rawText);
    expect(app.text()).toContain('Saving...');
    press('1');
    expect(api.annotate).toHaveBeenCalledExactlyOnceWith({ project_id: workspace().project_id, revision: 0, dataset: 'posts', index: 0 }, 'Tenth');
    finish(ok(workspace(2, 1, 1)));
    await flushPromises();
    expect(app.get('.record-text').text()).toBe('Other post');
    expect(app.text()).toContain('Post #3 / 3');
    expect(document.activeElement?.getAttribute('data-navigation-focus')).not.toBeNull();
  });

  it('leaves repeated keys, native button activation, held composition, and modal input alone', async () => {
    const { app, api, resume, clickButton } = await openApp();
    await resume();
    const label = app.get('button[aria-keyshortcuts="1"]').element as HTMLButtonElement;
    label.focus();
    expect(press(' ', {}, label).defaultPrevented).toBe(false);
    expect(api.skip).not.toHaveBeenCalled();
    expect(press('1', { repeat: true }).defaultPrevented).toBe(false);
    expect(press('1', { isComposing: true }).defaultPrevented).toBe(false);
    await clickButton('Go to...');
    const field = app.get('dialog input');
    expect(press('1', {}, field.element).defaultPrevented).toBe(false);
    expect(press('ArrowRight').defaultPrevented).toBe(false);
    expect(api.annotate).not.toHaveBeenCalled();
    expect(api.navigate).not.toHaveBeenCalled();
    await field.setValue('3');
    await app.get('dialog form').trigger('submit');
    await flushPromises();
    expect(api.jump).toHaveBeenCalledWith(expect.objectContaining({ index: 0 }), 2);
    expect(app.find('dialog').exists()).toBe(false);
  });

  it('freezes changes after a recovery error and adopts the reconciled state without replay', async () => {
    const { app, api, resume, clickButton } = await openApp();
    await resume();
    api.annotate.mockResolvedValueOnce({ ok: false, error: { code: 'RECOVERY_REQUIRED', message: 'The output needs repair.', retryable: true } });
    expect(press('1').defaultPrevented).toBe(true);
    await flushPromises();
    expect(app.text()).toContain('Recovery required');
    expect(app.get('.record-text').element.textContent).toBe(rawText);
    expect(app.get('button[aria-keyshortcuts="1"]').attributes('disabled')).toBeDefined();
    press('1');
    await clickButton('Retry Save');
    expect(api.annotate).toHaveBeenCalledTimes(1);
    expect(app.get('.record-text').text()).toBe('Other post');
    expect(app.text()).toContain('All changes saved');
  });

  it('retains the record after an ordinary save failure and refreshes stale state without replay', async () => {
    const { app, api, resume } = await openApp();
    await resume();
    api.annotate.mockResolvedValueOnce({ ok: false, error: { code: 'IO_ERROR', message: 'The file is in use.', retryable: true } });
    press('1');
    await flushPromises();
    expect(app.text()).toContain('Save failed');
    expect(app.get('.record-text').text()).toContain('こんにちは');
    api.annotate.mockResolvedValueOnce({ ok: false, error: { code: 'STALE_REVISION', message: 'The record changed.', retryable: true } });
    press('1');
    await flushPromises();
    expect(api.annotate).toHaveBeenCalledTimes(2);
    expect(api.get_state).toHaveBeenCalledTimes(1);
    expect(app.get('.record-text').text()).toBe('Other post');
  });

  it('only skips a labeled record after confirmation and can switch to an empty dataset', async () => {
    const { app, api, resume, clickButton } = await openApp();
    api.resume_project.mockResolvedValueOnce(ok({ ...workspace(), record: { ...workspace().record!, state: 'annotated', label: 'Good' } }));
    await resume();
    await clickButton('Skip');
    expect(app.get('dialog').text()).toContain('removes');
    expect(api.skip).not.toHaveBeenCalled();
    await clickButton('Cancel');
    expect(api.skip).not.toHaveBeenCalled();
    await clickButton('Skip');
    await clickButton('Skip and remove label');
    expect(api.skip).toHaveBeenCalledWith(expect.objectContaining({ index: 0 }), true);
    await app.get('button[data-dataset="replies"]').trigger('click');
    await flushPromises();
    expect(app.text()).toContain('No eligible records');
    expect(app.find('.record-text').exists()).toBe(false);
  });
});

describe('new project', () => {
  it('keeps the path when the picker is canceled and requires labels plus an explicit dataset', async () => {
    const { app, api, clickButton } = await openApp();
    await clickButton('New Annotation Project');
    const path = app.get('#database-path');
    await path.setValue(workspace().source_db);
    await clickButton('Browse...');
    expect((path.element as HTMLInputElement).value).toBe(workspace().source_db);
    await app.get('form').trigger('submit');
    await flushPromises();
    const label = app.get('#draft-label');
    await label.setValue('  Good  ');
    expect(press('Enter', { isComposing: true }, label.element).defaultPrevented).toBe(false);
    expect(app.findAll('#label-order option')).toHaveLength(0);
    await clickButton('Add');
    await label.setValue('Good');
    await clickButton('Add');
    expect(app.text()).toContain('already exists');
    const start = app.findAll('button').find((button) => button.text() === 'Start Annotation');
    expect(start?.attributes('disabled')).toBeDefined();
    await app.get('input[value="replies"]').setValue(true);
    await clickButton('Start Annotation');
    expect(api.create_project).toHaveBeenCalledExactlyOnceWith('extraction', ['Good'], 'replies');
  });

  it('only offers overwrite for a replaceable pair and never creates a project on cancel', async () => {
    const { app, api, clickButton } = await openApp();
    await clickButton('New Annotation Project');
    await app.get('#database-path').setValue(workspace().source_db);
    api.extract_database.mockResolvedValueOnce({ ok: false, error: { code: 'EXTRACTION_CONFLICT', message: 'An unfinished project protects the snapshots.', retryable: false } });
    await app.get('form').trigger('submit');
    await flushPromises();
    expect(app.find('dialog').exists()).toBe(false);
    expect(app.text()).toContain('unfinished project');
    api.extract_database.mockResolvedValueOnce({ ok: false, error: { code: 'EXTRACTION_CONFLICT', message: 'Replace extracted_posts_Example.json?', retryable: true } });
    await app.get('form').trigger('submit');
    await flushPromises();
    expect(app.get('dialog').text()).toContain('extracted_posts_Example.json');
    await clickButton('Cancel');
    expect(api.create_project).not.toHaveBeenCalled();
    expect(api.extract_database).toHaveBeenCalledTimes(2);
  });
});

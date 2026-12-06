import type { Command, WorkspaceState } from './types';

/** Identify editors, including nested elements inside a contenteditable region. */
export function isEditor(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.matches('input, textarea, select') || target.isContentEditable) return true;
  const editable = target.closest('[contenteditable]');
  return editable !== null && editable.getAttribute('contenteditable') !== 'false';
}

/** Translate a key into a command without consuming native editing or button keys.
 * @param event The current keyboard event; repeat and composition state are respected.
 * @param state A workspace with labels and current record, or null in setup screens.
 * @returns A command to check against the available controls, or null for a native key.
 */
export function readShortcut(event: KeyboardEvent, state: WorkspaceState | null): Command | null {
  if (event.defaultPrevented || event.repeat || event.isComposing || event.key === 'Process' ||
      event.altKey || event.metaKey || event.shiftKey || isEditor(event.target) || isEditor(document.activeElement)) return null;
  const selection = window.getSelection();
  if (selection && !selection.isCollapsed) return null;

  if (event.ctrlKey) {
    switch (event.key.toLowerCase()) {
      case 'o': return { kind: 'new' };
      case 'q': return { kind: 'exit' };
      case 's': return state ? { kind: 'save' } : null;
      case 'z': return state ? { kind: 'undo' } : null;
      case 'g': return state ? { kind: 'jump' } : null;
      default: return null;
    }
  }
  if (!state) return null;
  if (event.key === 'ArrowLeft') return { kind: 'previous' };
  if (event.key === 'ArrowRight') return { kind: 'next' };
  if (event.key === ' ') {
    const native = 'button, summary, a[href], [role="button"]';
    if ((event.target instanceof Element && event.target.closest(native)) || document.activeElement?.closest(native)) return null;
    return { kind: 'skip' };
  }
  if (/^[1-9]$/.test(event.key)) {
    const label = state.labels[Number(event.key) - 1];
    if (label !== undefined) return { kind: 'label', label };
  }
  return null;
}

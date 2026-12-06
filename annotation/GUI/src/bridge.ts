import type { BridgeError, DesktopApi, Result } from './types';

declare global {
  interface Window {
    pywebview?: { api?: DesktopApi };
  }
}

/** Preserve the structured error while letting a single catch branch render the message. */
export class BridgeFailure extends Error {
  constructor(readonly details: BridgeError) {
    super(details.message);
  }
}

/** Wait for the injected API or reject with a visible startup diagnostic.
 * @param timeoutMs Time to wait in milliseconds if the API is not already ready.
 * @returns The local API, once its methods are available.
 */
export function waitForBridge(timeoutMs = 8000): Promise<DesktopApi> {
  return new Promise((resolve, reject) => {
    function checkReady() {
      const api = window.pywebview?.api;
      // PyWebView first injects an empty object, then attaches the exposed methods.
      if (typeof api?.get_preferences !== 'function') return;
      window.clearTimeout(timeout);
      window.removeEventListener('pywebviewready', checkReady);
      resolve(api);
    }
    const timeout = window.setTimeout(() => {
      window.removeEventListener('pywebviewready', checkReady);
      reject(new Error('The desktop connection did not start. Launch Twitter Annotator from the executable or Python launcher.'));
    }, timeoutMs);
    window.addEventListener('pywebviewready', checkReady);
    checkReady();
  });
}

/** Return the typed operation data, or throw its structured bridge error. */
export async function requireResult<T>(response: Promise<Result<T>>): Promise<T> {
  const result = await response;
  if (!result.ok) throw new BridgeFailure(result.error);
  return result.data;
}

/** Convert unexpected transport failures to a message without displaying their internals. */
export function describeFailure(error: unknown): BridgeError {
  return error instanceof BridgeFailure ? error.details : {
    code: 'INTERNAL_ERROR', message: 'The desktop connection could not finish this action. Try again or reopen the app.', retryable: true,
  };
}

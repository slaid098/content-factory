/** Clipboard access with an honest boolean result for the manual-copy fallback. */

/** Copy text to the clipboard and report whether the operation succeeded. */
export async function copyText(text: string): Promise<boolean> {
  if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
    return false;
  }
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

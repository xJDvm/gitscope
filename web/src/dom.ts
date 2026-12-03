/** Small DOM helpers shared by the page modules. */

/**
 * Creates an element, setting its text with `textContent` so that API data is
 * never parsed as markup.
 */
export function element<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  text?: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (text !== undefined) {
    node.textContent = text;
  }
  return node;
}

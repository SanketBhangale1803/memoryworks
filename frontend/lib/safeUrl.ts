/* Links built from imported data (source URLs, connector results, pull request
   links) open only when they are http(s). A `javascript:` or `data:` URL planted
   in a source must never become a clickable link. React 19 also blocks
   `javascript:` hrefs; this keeps every other scheme out too. */
export function safeExternalHref(value: string | null | undefined): string | undefined {
  const candidate = (value ?? "").trim();
  if (!candidate) return undefined;
  try {
    const url = new URL(candidate);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : undefined;
  } catch {
    return undefined;
  }
}

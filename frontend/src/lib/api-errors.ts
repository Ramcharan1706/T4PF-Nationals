/** Convert FastAPI validation details into readable, non-sensitive messages. */
const labelFor = (field: string) => field.replaceAll("_", " ").replace(/^./, c => c.toUpperCase());
const isObject = (value: unknown): value is Record<string, unknown> => typeof value === "object" && value !== null;

export function errorMessage(body: unknown, fallback: string): string {
  const detail = isObject(body) ? body.detail ?? body.message : body;
  if (typeof detail === "string" && detail.trim()) return detail;
  const issues = Array.isArray(detail) ? detail : isObject(detail) ? [detail] : [];
  const messages = issues.flatMap(issue => {
    if (!isObject(issue) || typeof issue.msg !== "string") return [];
    const path = Array.isArray(issue.loc) ? issue.loc.filter(part => typeof part === "string" && !["body", "query", "path", "form", "header"].includes(part)) : [];
    const field = path.length ? labelFor(String(path.at(-1))) + ": " : "";
    // Do not include the validation input: it can contain a password or other private data.
    return [field + issue.msg.replace(/^Value error,\s*/i, "")];
  });
  return messages.length ? [...new Set(messages)].join("; ") : fallback;
}

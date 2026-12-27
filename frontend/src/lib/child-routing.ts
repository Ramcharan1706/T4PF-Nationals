/** UUIDs are canonical. Legacy name slugs are accepted only when unambiguous. */
export function resolveChildRoute<T extends { id: string; slug: string }>(children: readonly T[], slugOrId: string): T | null {
  const exact = children.find(child => child.id === slugOrId);
  if (exact) return exact;
  const matches = children.filter(child => child.slug === slugOrId);
  return matches.length === 1 ? matches[0] : null;
}

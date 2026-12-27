import { apiFetch, type UserProfile } from "./api";
import { resolveChildRoute } from "./child-routing";

export type LiveChild = {
  id: string;
  name: string;
  age: number;
  organization_id: string;
  therapist_id: string;
  caregiver_ids: string[];
  mastery: number;
  adherence: number;
  last_practice?: string | null;
  slug: string;
  initials: string;
  color: string;
};

const palette = ["#f5b65f", "#8fbfc0", "#dca1b7", "#9dbb9b", "#c6a5d8"];
let children: LiveChild[] = [];
let profile: UserProfile | null = null;
let selectedChildId: string | null = null;

const slugify = (name: string) => name.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
const initials = (name: string) => name.split(/\s+/).map(p => p[0]).join("").slice(0, 2).toUpperCase();
export const normalizeLiveChild = (child: Omit<LiveChild, "slug" | "initials" | "color">, index = 0): LiveChild => ({ ...child, caregiver_ids: child.caregiver_ids || [], slug: slugify(child.name), initials: initials(child.name), color: palette[index % palette.length] });

let contextVersion = 0;
export async function loadLiveContext(nextProfile?: UserProfile) {
  const version = ++contextVersion;
  const priorProfileId = profile?.id;
  const priorRole = profile?.role;
  const priorSelection = selectedChildId;
  const next = nextProfile || await apiFetch<UserProfile>("/api/auth/profile");
  let rows: LiveChild[] = [];
  if (next.role === "therapist" || next.role === "admin") {
    rows = await apiFetch<LiveChild[]>("/api/therapists/me/caseload").then(items => items.map(normalizeLiveChild));
  } else if (next.role === "caregiver") {
    rows = await apiFetch<LiveChild[]>("/api/caregivers/me/children").then(items => items.map(normalizeLiveChild));
  } else if (next.child_id) {
    const child = await apiFetch<LiveChild>(`/api/children/${next.child_id}`);
    rows = [normalizeLiveChild(child)];
  }
  if (version !== contextVersion) return next;
  profile = next;
  children = rows;
  selectedChildId = priorProfileId === next.id && priorRole === next.role && children.some(child => child.id === priorSelection)
    ? priorSelection : children[0]?.id || next.child_id || null;
  window.dispatchEvent(new Event("sound-buddy-data-change"));
  return next;
}

export function getLiveProfile() { return profile; }
export function getLiveChildren() { return children; }
export function setLiveChildren(next: LiveChild[]) { children = next; if (!selectedChildId || !children.some(child => child.id === selectedChildId)) selectedChildId = children[0]?.id || null; window.dispatchEvent(new Event("sound-buddy-data-change")); }
export function getSelectedLiveChild() { return children.find(c => c.id === selectedChildId) || children[0] || null; }
export function setSelectedLiveChild(id: string) { if (!children.some(child => child.id === id) || selectedChildId === id) return; selectedChildId = id; window.dispatchEvent(new Event("sound-buddy-data-change")); }
export function findLiveChild(slugOrId: string) { return resolveChildRoute(children, slugOrId); }
export function subscribeLiveData(listener: () => void) { window.addEventListener("sound-buddy-data-change", listener); return () => window.removeEventListener("sound-buddy-data-change", listener); }

export function clearLiveContext() { contextVersion++; children = []; profile = null; selectedChildId = null; }

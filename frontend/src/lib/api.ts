import { errorMessage } from "./api-errors";

const configuredApiBase = (import.meta.env.VITE_API_URL || "").replace(/\/$/, "");
// Local Vite development uses the configured proxy. Production builds must
// receive an explicit backend origin and must never fall back to Vercel /api.
const API_BASE = configuredApiBase || (import.meta.env.DEV ? "" : null);

if (API_BASE === null) {
  throw new Error("VITE_API_URL is not configured");
}

export type Role = "therapist" | "caregiver" | "child" | "admin";
export type UserProfile = { id: string; name: string; email: string; username?: string | null; role: Role; organization_id: string; child_id?: string | null; available_roles?: Role[] };
export class ApiError extends Error {
  constructor(public readonly status: number, message: string) { super(message); this.name = "ApiError"; }
}

async function request(url: string, options: RequestInit): Promise<Response> {
  try { return await fetch(url, options); }
  catch { throw new ApiError(0, "Cannot reach Sound Buddy. Check your connection and try again."); }
}

export type AuthSession = { access_token: string; token_type: string; user: UserProfile };

const ACCESS_KEY = "sound-buddy-access-token";
const PROFILE_KEY = "sound-buddy-profile";

export async function signIn(email: string, password: string): Promise<UserProfile> {
  const response = await request(`${API_BASE}/api/auth/login`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "ngrok-skip-browser-warning": "true",
    },
    body: JSON.stringify({ email, password }),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(response.status, errorMessage(body, "Unable to sign in"));
  const session = body as AuthSession;
  sessionStorage.setItem(ACCESS_KEY, session.access_token);
  sessionStorage.setItem(PROFILE_KEY, JSON.stringify(session.user));
  window.dispatchEvent(new Event("sound-buddy-auth-change"));
  return session.user;
}

export async function getRegistrationOptions(): Promise<{ therapist_invite_required: boolean }> {
  const response = await request(`${API_BASE}/api/auth/registration-options`, { headers: { "ngrok-skip-browser-warning": "true" } });
  const body = await response.json().catch(() => null);
  if (!response.ok || typeof body?.therapist_invite_required !== "boolean") throw new ApiError(response.status, "Registration options are temporarily unavailable.");
  return body;
}

export async function signUp({ name, email, password, role, username, therapistInviteCode }: { name: string; email: string; password: string; role: Role; username?: string; therapistInviteCode?: string }): Promise<UserProfile> {
  const response = await request(`${API_BASE}/api/auth/register`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "ngrok-skip-browser-warning": "true",
    },
    body: JSON.stringify({ name, email, password, role, username, therapist_invite_code: therapistInviteCode }),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = errorMessage(body, "Unable to create account");
    throw new ApiError(response.status, response.status === 409
      ? "That email or username is already registered. If this is your account, sign in instead; otherwise choose a different email or username. Your clinic can link an existing therapist account as a caregiver."
      : message);
  }
  const session = body as AuthSession;
  sessionStorage.setItem(ACCESS_KEY, session.access_token);
  sessionStorage.setItem(PROFILE_KEY, JSON.stringify(session.user));
  window.dispatchEvent(new Event("sound-buddy-auth-change"));
  return session.user;
}

export async function switchWorkspace(role: "therapist" | "caregiver"): Promise<UserProfile> {
  const session = await apiFetch<AuthSession>("/api/auth/workspace", { method: "POST", body: JSON.stringify({ role }) });
  sessionStorage.setItem(ACCESS_KEY, session.access_token);
  sessionStorage.setItem(PROFILE_KEY, JSON.stringify(session.user));
  window.dispatchEvent(new Event("sound-buddy-auth-change"));
  return session.user;
}

export function getAccessToken() { return sessionStorage.getItem(ACCESS_KEY); }

export function clearSession() {
  sessionStorage.removeItem(ACCESS_KEY);
  sessionStorage.removeItem(PROFILE_KEY);
  window.dispatchEvent(new Event("sound-buddy-auth-change"));
}

export async function signOut() {
  clearSession();
}

export async function loadProfile(force = false): Promise<UserProfile> {
  if (!force) {
    try { const cached = sessionStorage.getItem(PROFILE_KEY); if (cached) return JSON.parse(cached) as UserProfile; } catch { /* ignore */ }
  }
  const profile = await apiFetch<UserProfile>("/api/auth/profile");
  sessionStorage.setItem(PROFILE_KEY, JSON.stringify(profile));
  return profile;
}

async function authenticatedResponse(path: string, options: RequestInit = {}): Promise<Response> {
  const token = getAccessToken();
  if (!token) throw new ApiError(401, "Please sign in again.");
  const headers = new Headers(options.headers);
  if (options.body && !(options.body instanceof FormData) && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  headers.set("ngrok-skip-browser-warning", "true");
  headers.set("Authorization", `Bearer ${token}`);
  const response = await request(`${API_BASE}${path}`, { ...options, headers });
  if (response.status === 401) {
    if (getAccessToken() === token) clearSession();
    throw new ApiError(401, "Your session has expired. Please sign in again.");
  }
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw new ApiError(response.status, errorMessage(body, `Request failed (${response.status}). Please try again.`));
  }
  return response;
}

export async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await authenticatedResponse(path, options);
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export async function apiFetchAudio(attemptId: string, signal?: AbortSignal): Promise<Blob> {
  const response = await authenticatedResponse(`/api/attempts/${encodeURIComponent(attemptId)}/audio`, {
    signal, cache: "no-store", redirect: "error",
  });
  const type = (response.headers.get("content-type") || "").split(";")[0];
  if (!["audio/webm", "audio/ogg", "audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp4", "audio/aac"].includes(type)) {
    throw new ApiError(415, "This recording cannot be played.");
  }
  const blob = await response.blob();
  if (!blob.size || blob.size > 5 * 1024 * 1024) throw new ApiError(415, "This recording cannot be played.");
  return blob;
}

export async function apiFetchForm<T>(path: string, formData: FormData): Promise<T> {
  return apiFetch<T>(path, { method: "POST", body: formData });
}

export function getStoredProfile(): UserProfile | null {
  try { const value = sessionStorage.getItem(PROFILE_KEY); return value ? JSON.parse(value) as UserProfile : null; } catch { return null; }
}

export function roleDestination(role: Role) {
  if (role === "therapist" || role === "admin") return "/app/therapist/dashboard";
  if (role === "child") return "/app/child/practice";
  return "/app/caregiver/dashboard";
}

export function apiWebSocketUrl() {
  if (!API_BASE) {
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${protocol}//${window.location.host}/ws`;
  }
  const base = API_BASE.replace(/^http:/, "ws:").replace(/^https:/, "wss:");
  return `${base}/ws`;
}

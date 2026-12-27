import { type ReactNode, useEffect, useState } from "react";
import { Link } from "wouter";
import { loadLiveContext, clearLiveContext } from "@/lib/live-store";
import { ApiError, clearSession, getAccessToken, loadProfile, roleDestination, type Role, type UserProfile } from "@/lib/api";
import { startRealtime } from "@/lib/realtime";

const allowed: Record<string, Role[]> = {
  therapist: ["therapist", "admin"],
  caregiver: ["caregiver"],
  child: ["child", "caregiver"],
};

export function RoleGuard({ role, children }: { role: keyof typeof allowed; children: ReactNode }) {
  const [profile, setProfile] = useState<UserProfile | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const signIn = () => { clearSession(); clearLiveContext(); window.location.replace("/login"); };

  useEffect(() => {
    let active = true;
    let stopRealtime: (() => void) | undefined;
    setLoading(true); setError(""); setProfile(null);
    if (!getAccessToken()) { signIn(); return; }
    (async () => {
      try {
        const loaded = await loadProfile(true);
        if (!active) return;
        if (!allowed[role].includes(loaded.role)) { window.location.replace(roleDestination(loaded.role)); return; }
        await loadLiveContext(loaded);
        if (!active) return;
        setProfile(loaded);
        stopRealtime = startRealtime();
      } catch (err) {
        if (!active) return;
        if (err instanceof ApiError && err.status === 401) { signIn(); return; }
        clearLiveContext();
        setError(err instanceof Error ? err.message : "Unable to load your account.");
      } finally { if (active) setLoading(false); }
    })();
    return () => { active = false; stopRealtime?.(); };
  }, [role, retry]);

  useEffect(() => {
    const refresh = (event: Event) => {
      if ((event as CustomEvent).detail?.type === "workspace_changed") {
        setLoading(true); setRetry(n => n+1);
      }
    };
    window.addEventListener("sound-buddy-realtime", refresh);
    return () => window.removeEventListener("sound-buddy-realtime", refresh);
  }, []);

  if (loading) return <div className="sb-page grid min-h-dvh place-items-center p-6"><div className="sb-card p-8 text-center"><div className="mx-auto h-8 w-8 animate-spin rounded-full border-2 border-[#d8634f] border-t-transparent" /><p role="status" className="mt-4 text-sm">Loading your care workspace…</p></div></div>;
  if (error || !profile || !allowed[role].includes(profile.role)) return <div className="sb-page grid min-h-dvh place-items-center p-6"><div className="sb-card max-w-md p-8 text-center"><h1 className="sb-display text-3xl font-semibold">Unable to open this workspace.</h1><p role="alert" className="mt-3 text-sm leading-6">{error || "Your account does not have access to this area."}</p><div className="mt-6 flex flex-wrap justify-center gap-2"><button onClick={() => setRetry(n => n+1)} className="sb-button sb-button-primary">Retry</button><button onClick={signIn} className="sb-button sb-button-outline">Sign in again</button><Link href="/" className="sb-button sb-button-outline">Home</Link></div></div></div>;
  return children;
}

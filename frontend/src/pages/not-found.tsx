import { Link } from "wouter";
import { getStoredProfile, roleDestination } from "@/lib/api";

export default function NotFound() {
  const profile = getStoredProfile();
  return <main className="sb-page grid min-h-dvh place-items-center p-6"><div className="sb-card max-w-md p-8 text-center"><h1 className="sb-display text-3xl font-semibold">Page not found</h1><p className="mt-3 text-sm">This link may be outdated. Return to your workspace or the homepage.</p><div className="mt-6 flex flex-wrap justify-center gap-2"><Link href={profile ? roleDestination(profile.role) : "/login"} className="sb-button sb-button-primary">{profile ? "Open workspace" : "Sign in"}</Link><Link href="/" className="sb-button sb-button-outline">Home</Link></div></div></main>;
}

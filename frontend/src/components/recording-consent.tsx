import { useCallback, useEffect, useRef, useState } from "react";
import { Mic, ShieldCheck } from "lucide-react";
import { apiFetch, apiFetchForm } from "@/lib/api";

export function useRecordingConsent(childId?: string) {
  const [status, setStatus] = useState<{ childId?: string; granted: boolean | null; error: string }>({ granted: null, error: "" });
  const requestRef = useRef(0);
  const refresh = useCallback(async () => {
    if (!childId) return false;
    const request = ++requestRef.current;
    try {
      const result = await apiFetch<{ granted: boolean }>(`/api/children/${childId}/recording-consent`);
      if (request === requestRef.current) setStatus({ childId, granted: result.granted, error: "" });
      return request === requestRef.current && result.granted;
    } catch {
      if (request === requestRef.current) setStatus({ childId, granted: null, error: "Recording permission could not be checked. Please try again." });
      return false;
    }
  }, [childId]);

  useEffect(() => {
    void refresh();
    const update = () => { void refresh(); };
    window.addEventListener("sound-buddy-realtime", update);
    window.addEventListener("focus", update);
    window.addEventListener("sound-buddy-consent-change", update);
    return () => {
      requestRef.current += 1;
      window.removeEventListener("sound-buddy-realtime", update);
      window.removeEventListener("focus", update);
      window.removeEventListener("sound-buddy-consent-change", update);
    };
  }, [refresh]);

  return { granted: status.childId === childId ? status.granted : null,
    error: status.childId === childId ? status.error : "", refresh };
}

export function RecordingConsentCard({ childId, childName }: { childId: string; childName: string }) {
  const { granted, error, refresh } = useRecordingConsent(childId);
  const [confirmed, setConfirmed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  useEffect(() => { setConfirmed(false); setSaveError(""); }, [childId]);

  const save = async (grant: boolean) => {
    if (grant && !confirmed) return;
    setSaving(true);
    setSaveError("");
    try {
      const form = new FormData();
      form.append("consent_type", "speech_recording");
      form.append("granted", String(grant));
      await apiFetchForm(`/api/children/${childId}/consent`, form);
      await refresh();
      setConfirmed(false);
      window.dispatchEvent(new Event("sound-buddy-consent-change"));
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Unable to save recording permission.");
    } finally {
      setSaving(false);
    }
  };

  return <section className="sb-card mt-6 p-5 sm:p-6" aria-labelledby="recording-consent-title">
    <div className="flex items-start justify-between gap-4">
      <div className="flex items-center gap-3">
        <div className="grid h-11 w-11 place-items-center rounded-xl bg-[#e0efeb] text-[#245c55]"><ShieldCheck size={23}/></div>
        <div><h3 id="recording-consent-title" className="sb-display text-xl font-semibold">Speech recording permission</h3>
          <p className="text-sm text-[#617873]">{childName}</p></div>
      </div>
      <span className={`rounded-full px-3 py-1 text-xs font-bold ${granted ? "bg-[#e0efeb] text-[#245c55]" : "bg-[#fff0d0] text-[#795c22]"}`}>
        {granted === null ? "Checking" : granted ? "Enabled" : "Not enabled"}
      </span>
    </div>
    <p className="mt-4 text-sm leading-6 text-[#48665f]">
      Practice recordings are processed by the configured speech recognition service and stored privately for authorized care-team access.
      The scores are practice feedback, not a clinical assessment.
      You can withdraw permission for future processing and access; withdrawal does not automatically delete earlier recordings.
    </p>
    {!granted && granted !== null && <label className="mt-4 flex items-start gap-3 text-sm text-[#203d3a]">
      <input type="checkbox" className="mt-1 h-4 w-4 accent-[#245c55]" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />
      <span>I am authorized to consent to this child's speech recording and processing.</span>
    </label>}
    {(error || saveError) && <p role="alert" className="mt-3 text-sm font-semibold text-[#a44f40]">{saveError || error}</p>}
    <div className="mt-4 flex flex-wrap gap-3">
      {granted === true ? <button type="button" className="sb-button sb-button-outline" disabled={saving} onClick={() => void save(false)}>Withdraw permission</button>
      : <button type="button" className="sb-button sb-button-primary" disabled={saving || granted === null || !confirmed} onClick={() => void save(true)}><Mic size={16}/> Allow recordings</button>}
      {granted === null && <button type="button" className="sb-button sb-button-outline" onClick={() => void refresh()}>Check again</button>}
      {saving && <span role="status" className="text-sm text-[#617873]">Saving…</span>}
    </div>
  </section>;
}

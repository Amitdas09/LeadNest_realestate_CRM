import { Download, FileText, Loader2, Mic } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { fetchBlob } from "../lib/api";

export const fmtSize = (n?: number) =>
  !n ? "" : n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`;

/** True when a media message has a caption of its own (not just "📷 Photo" etc.). */
export const hasCaption = (m: any) => !!m.body && !/^(📷 Photo|🎬 Video|🎵 Audio|🎤 Voice note|📄 .*|Sticker)$/.test(m.body);

function useBlobUrl(path: string | null) {
  const [url, setUrl] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    if (!path) return;
    let alive = true;
    let made: string | null = null;
    fetchBlob(path)
      .then((b) => { if (alive) { made = URL.createObjectURL(b); setUrl(made); } })
      .catch((e) => alive && setErr(e.message || "Could not load the file"));
    return () => { alive = false; if (made) URL.revokeObjectURL(made); };
  }, [path]);
  return { url, err };
}

/** A photo, video, audio / voice note or document inside a chat bubble. */
export function MediaView({ convId, m }: { convId: string; m: any }) {
  const kind: string = m.kind;
  const mime: string = m.media?.mime || "";
  const path = `/api/v1/conversations/${convId}/media/${m.id}`;
  const inline = ["image", "sticker", "video", "audio", "voice"].includes(kind);
  const { url, err } = useBlobUrl(inline ? path : null);
  const [opening, setOpening] = useState(false);

  if (!inline) {
    const open = async () => {
      setOpening(true);
      try {
        const u = URL.createObjectURL(await fetchBlob(path));
        const a = document.createElement("a");
        a.href = u;
        a.target = "_blank";
        a.rel = "noopener";
        if (mime !== "application/pdf") a.download = m.media?.name || "file";
        a.click();
        setTimeout(() => URL.revokeObjectURL(u), 60_000);
      } catch (e: any) {
        window.alert(e.message || "Could not open the file");
      } finally {
        setOpening(false);
      }
    };
    return (
      <button type="button" onClick={open} className="mb-1 flex w-full min-w-[220px] items-center gap-3 rounded-xl bg-white/80 p-2.5 text-left ring-1 ring-black/5 transition-colors hover:bg-white">
        <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-red-50 text-red-600"><FileText className="h-5 w-5" /></span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium text-ink">{m.media?.name || "Document"}</span>
          <span className="block text-2xs text-ink-3">{(mime.split("/")[1] || "file").toUpperCase()}{m.media?.size ? ` · ${fmtSize(m.media.size)}` : ""}</span>
        </span>
        {opening ? <Loader2 className="h-4 w-4 animate-spin text-ink-3" /> : <Download className="h-4 w-4 text-ink-3" />}
      </button>
    );
  }
  if (err) return <div className="mb-1 rounded-lg bg-white/70 px-3 py-2 text-xs text-ink-3">{err}</div>;
  if (!url) return <div className="mb-1 flex h-24 w-52 items-center justify-center rounded-lg bg-black/5"><Loader2 className="h-5 w-5 animate-spin text-ink-4" /></div>;
  if (kind === "image" || kind === "sticker")
    return <a href={url} target="_blank" rel="noopener"><img src={url} alt={m.media?.name || "Photo"} className="mb-1 max-h-72 max-w-full rounded-lg object-cover" /></a>;
  if (kind === "video") return <video src={url} controls className="mb-1 max-h-72 max-w-full rounded-lg" />;
  return (
    <div className="mb-1 flex items-center gap-2">
      {kind === "voice" && <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-brand-100 text-brand-700"><Mic className="h-4 w-4" /></span>}
      <audio src={url} controls className="h-10 w-64 max-w-full" />
    </div>
  );
}

/** Browser voice recording (MediaRecorder). stop() resolves with the recording, cancel() discards it. */
export function useRecorder() {
  const [recording, setRecording] = useState(false);
  const [secs, setSecs] = useState(0);
  const rec = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);
  const stream = useRef<MediaStream | null>(null);
  const timer = useRef<number | undefined>(undefined);

  const release = () => {
    window.clearInterval(timer.current);
    stream.current?.getTracks().forEach((t) => t.stop());
    stream.current = null;
    setRecording(false);
  };

  const start = async () => {
    const s = await navigator.mediaDevices.getUserMedia({ audio: true });
    stream.current = s;
    const type = ["audio/ogg;codecs=opus", "audio/webm;codecs=opus", "audio/webm", "audio/mp4"]
      .find((t) => typeof MediaRecorder !== "undefined" && MediaRecorder.isTypeSupported(t)) || "";
    const r = new MediaRecorder(s, type ? { mimeType: type } : undefined);
    chunks.current = [];
    r.ondataavailable = (e) => { if (e.data.size) chunks.current.push(e.data); };
    r.start(250);
    rec.current = r;
    setSecs(0);
    setRecording(true);
    timer.current = window.setInterval(() => setSecs((x) => x + 1), 1000);
  };

  const finish = (keep: boolean) => new Promise<Blob | null>((resolve) => {
    const r = rec.current;
    const done = () => {
      release();
      resolve(keep && chunks.current.length ? new Blob(chunks.current, { type: r?.mimeType || "audio/webm" }) : null);
    };
    if (!r || r.state === "inactive") return done();
    r.onstop = done;
    r.stop();
  });

  useEffect(() => () => release(), []);
  return { recording, secs, start, stop: () => finish(true), cancel: () => finish(false) };
}

export const voiceFileName = (b: Blob) =>
  b.type.includes("ogg") ? "voice-note.ogg" : b.type.includes("mp4") ? "voice-note.m4a" : "voice-note.webm";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { Loader2, Search, X } from "lucide-react";
import { forwardRef, useEffect, useRef, useState, type KeyboardEvent } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../lib/api";
import { STATUS_LABEL } from "../lib/format";

/** Wait until the user stops typing for `ms` before using the value. */
export function useDebounced<T>(value: T, ms = 300): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = window.setTimeout(() => setV(value), ms);
    return () => window.clearTimeout(t);
  }, [value, ms]);
  return v;
}

/**
 * Top-bar lead search: results appear while typing (name, phone, lead ID, email, property).
 * ↑/↓ to move, Enter to open a lead (or see all results), Esc to close.
 */
export const SearchBox = forwardRef<HTMLInputElement, { className?: string; placeholder?: string; onDone?: () => void; shortcut?: boolean }>(
  function SearchBox({ className, placeholder = "Search leads", onDone, shortcut }, ref) {
    const nav = useNavigate();
    const [q, setQ] = useState("");
    const [open, setOpen] = useState(false);
    const [active, setActive] = useState(-1);
    const box = useRef<HTMLDivElement>(null);
    const term = useDebounced(q.trim(), 250);
    const res = useQuery({
      queryKey: ["quick-search", term],
      queryFn: () => api("/api/v1/leads", { query: { q: term, limit: 6 } }),
      enabled: term.length >= 2,
      staleTime: 10_000,
    });
    const items: any[] = term.length >= 2 ? res.data?.items || [] : [];

    useEffect(() => { setActive(-1); }, [term]);
    useEffect(() => {
      const close = (e: MouseEvent) => { if (box.current && !box.current.contains(e.target as Node)) setOpen(false); };
      document.addEventListener("mousedown", close);
      return () => document.removeEventListener("mousedown", close);
    }, []);

    const finish = (to: string) => { setOpen(false); setQ(""); onDone?.(); nav(to); };
    const seeAll = () => q.trim() && finish(`/leads?q=${encodeURIComponent(q.trim())}`);
    const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
      if (e.key === "ArrowDown") { e.preventDefault(); setOpen(true); setActive((i) => Math.min(i + 1, items.length - 1)); }
      else if (e.key === "ArrowUp") { e.preventDefault(); setActive((i) => Math.max(i - 1, -1)); }
      else if (e.key === "Escape") { setOpen(false); (e.target as HTMLInputElement).blur(); }
      else if (e.key === "Enter") { e.preventDefault(); active >= 0 && items[active] ? finish(`/leads/${items[active].id}`) : seeAll(); }
    };
    const showPanel = open && term.length >= 2;

    return (
      <div ref={box} role="search" className={clsx("relative", className)}>
        <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-4" aria-hidden />
        <input ref={ref} value={q} onChange={(e) => { setQ(e.target.value); setOpen(true); }} onFocus={() => setOpen(true)} onKeyDown={onKey}
          aria-label="Search leads" placeholder={placeholder} enterKeyHint="search" autoComplete="off"
          role="combobox" aria-expanded={showPanel} aria-controls="quick-search-results"
          className="input h-9 bg-canvas pl-9 pr-9" />
        {q ? (
          <button type="button" onClick={() => { setQ(""); setOpen(false); }} aria-label="Clear search"
            className="absolute right-2 top-1/2 -translate-y-1/2 rounded-full p-1 text-ink-4 hover:bg-slate-100 hover:text-ink"><X className="h-3.5 w-3.5" /></button>
        ) : shortcut && (
          <kbd className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 rounded border border-line bg-white px-1.5 font-mono text-2xs text-ink-4">/</kbd>
        )}
        {showPanel && (
          <div id="quick-search-results" role="listbox" className="absolute left-0 right-0 top-full z-50 mt-1.5 min-w-[280px] overflow-hidden rounded-xl border border-line bg-white shadow-lg">
            {res.isFetching && !items.length ? (
              <div className="flex items-center gap-2 px-3 py-3 text-xs text-ink-3"><Loader2 className="h-3.5 w-3.5 animate-spin" /> Searching…</div>
            ) : !items.length ? (
              <div className="px-3 py-3 text-xs text-ink-3">No leads match “{term}”. Try a name, phone number or lead ID.</div>
            ) : items.map((l, i) => (
              <button key={l.id} type="button" role="option" aria-selected={i === active} onMouseEnter={() => setActive(i)} onClick={() => finish(`/leads/${l.id}`)}
                className={clsx("flex w-full items-center gap-3 px-3 py-2 text-left", i === active ? "bg-brand-50" : "hover:bg-slate-50")}>
                <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-brand-100 text-xs font-semibold text-brand-800">
                  {(l.full_name || "?").split(" ").map((w: string) => w[0]).join("").toUpperCase().slice(0, 2)}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium text-ink">{l.full_name}</span>
                  <span className="block truncate text-2xs text-ink-3">{[l.phone_masked, l.property?.name, (STATUS_LABEL as any)[l.status] || l.status].filter(Boolean).join(" · ")}</span>
                </span>
              </button>
            ))}
            {items.length > 0 && (
              <button type="button" onClick={seeAll} className="block w-full border-t border-line px-3 py-2 text-left text-xs font-semibold text-brand-700 hover:bg-slate-50">
                See all results for “{q.trim()}” →
              </button>
            )}
          </div>
        )}
      </div>
    );
  });

import { useCallback, useEffect, useRef, useState } from 'react';
import { useAnnounce } from './announce';

export interface ShareCounts { to_sync: number | null; waits: number | null; check_complete?: boolean; last_checked_at?: number | null }
type ShareSyncPhase =
  | { phase: 'idle' | 'syncing' | 'background' }
  | { phase: 'synced'; pending: ShareCounts }
  | { phase: 'partial'; written: number; failed: number; pending: ShareCounts }
  | { phase: 'failed'; reason: string; pending?: ShareCounts | null };

export type ShareSyncStatus = ShareSyncPhase & { run_id: number };

interface SyncApi {
  shareSync(): Promise<ShareSyncStatus>;
  getShareSyncStatus(): Promise<ShareSyncStatus>;
  onShareSyncStatus(handler: (status: ShareSyncStatus) => void): Promise<() => void>;
}

export const changes = (count: number) => `${count} ${count === 1 ? 'change' : 'changes'}`;
export function incompleteCheck(toSync: number | null, waits: number | null) {
  const last = toSync == null || waits == null ? 'No completed check yet.'
    : `Last completed check: ${changes(toSync)} to sync, ${waits} waiting.`;
  return `Check incomplete after a recent edit. ${last}`;
}
function outcome(status: ShareSyncStatus) {
  switch (status.phase) {
    case 'synced': {
      const counts = status.pending;
      if (counts.check_complete === false) return incompleteCheck(counts.to_sync, counts.waits);
      return counts.waits ? `${counts.waits} waiting` : 'Synced';
    }
    case 'background': return 'Sync is still running in the background';
    case 'failed': return "Couldn't sync";
    case 'partial': return `${changes(status.written)} synced` + (status.failed ? `, ${status.failed} failed` : '');
    default: return '';
  }
}

/** Both webviews subscribe before reading Rust's retained result. */
export function useShareSync(api: SyncApi, applyCounts: (counts: ShareCounts) => void, onLiveFailure?: (run: number) => void) {
  const announce = useAnnounce();
  const starting = useRef<symbol | null>(null);
  const [ready, setReady] = useState(false);
  const [status, setStatus] = useState<ShareSyncStatus>({ phase: 'idle', run_id: 0 });
  const current = useRef<ShareSyncStatus | null>(null);
  const receive = useCallback((value: ShareSyncStatus, live: boolean) => {
    const last = current.current;
    if (last && value.run_id < last.run_id) return;
    // Events and command replies can arrive out of order for the same run.
    if (last?.run_id === value.run_id &&
        (last.phase === value.phase || last.phase === 'idle' || value.phase === 'syncing' ||
         (value.phase === 'background' && last.phase !== 'syncing'))) return;
    if (value.phase === 'background') starting.current = null;
    current.current = value;
    setStatus(value);
    if (live && 'pending' in value && value.pending) applyCounts(value.pending);
    if (live && (value.phase === 'failed' || value.phase === 'partial')) onLiveFailure?.(value.run_id);
    const result = outcome(value);
    if (live && result) announce('reason' in value && value.reason ? `${result}. ${value.reason}` : result);
  }, [announce, applyCounts, onLiveFailure]);
  const reconcile = useCallback(async () => {
    receive(await api.getShareSyncStatus(), false);
  }, [api, receive]);
  useEffect(() => {
    let disposed = false;
    let stop: (() => void) | undefined;
    api.onShareSyncStatus((value) => { if (!disposed) receive(value, true); })
      .then((unlisten) => { if (disposed) unlisten(); else stop = unlisten; })
      .catch(() => {}).finally(() => { if (!disposed) setReady(true); });
    return () => { disposed = true; stop?.(); };
  }, [api, receive]);
  const start = async () => {
    if (starting.current || current.current?.phase === 'syncing') return;
    const click = Symbol();
    starting.current = click;
    try { receive(await api.shareSync(), true); }
    catch (error) {
      if (starting.current !== click) return;
      setStatus({ phase: 'failed', run_id: current.current?.run_id ?? 0, reason: String(error) });
      onLiveFailure?.(current.current?.run_id ?? 0);
      announce(`Couldn't sync. ${String(error)}`);
    } finally { if (starting.current === click) starting.current = null; }
  };
  const busy = status.phase === 'syncing';
  const retry = status.phase === 'background' || status.phase === 'failed' || status.phase === 'partial';
  return { status, start, reconcile, busy, retry, ready, label: busy ? 'Syncing…' : retry ? 'Retry' : 'Sync user folders', result: outcome(status) };
}

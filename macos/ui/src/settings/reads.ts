// Requests for one workspace, pane or share status share a queued read: one
// running, and one more pass reserved behind it by a forced request.
//
// A pass an event asked for (automatic) starts only while Settings is on screen
// and no write holds the guard. So does every pass behind another one, whoever
// asked. A person's own action starts its first pass at once. Hidden, the key is
// marked dirty for the next open or selection. Behind a write, the pass is kept
// and asked for again when the write releases. A read that rejects still lets
// the pass behind it run; the request then rejects with the last pass's error,
// for the caller's own report, unless a later pass succeeded.
export interface ReadOptions { automatic?: boolean; recordCheck?: boolean }
type Read = (options: ReadOptions) => Promise<void>;
interface Slot {
  pending?: ReadOptions;
  done: Promise<void>;
}
function merge(a: ReadOptions, b: ReadOptions): ReadOptions {
  return { automatic: a.automatic && b.automatic, recordCheck: a.recordCheck || b.recordCheck };
}
const waiting = (slot: Slot): ReadOptions | undefined => slot.pending;

export class SettingsReads {
  private slots = new Map<string, Slot>();
  private deferred = new Map<string, { read: Read; options: ReadOptions }>();
  private live = true;
  private epoch = 0;
  readonly dirty = new Set<string>();

  constructor(private visible: () => Promise<boolean>, private writing: () => boolean) {}

  request(key: string, read: Read, options: ReadOptions = {}, force = true): Promise<void> {
    if (!this.live) return Promise.resolve();
    const active = this.slots.get(key);
    if (active) {
      if (active.pending) active.pending = merge(active.pending, options);
      else if (force) active.pending = options;
      return active.done;
    }

    const slot: Slot = { pending: options, done: Promise.resolve() };
    this.slots.set(key, slot);
    slot.done = Promise.resolve().then(() => this.run(key, slot, read)).finally(() => {
      if (this.slots.get(key) === slot) this.slots.delete(key);
    });
    return slot.done;
  }

  /** A write released the guard: ask again for what waited behind it. */
  resume(): void {
    const kept = [...this.deferred];
    this.deferred.clear();
    for (const [key, { read, options }] of kept) this.request(key, read, options).catch(() => {});
  }

  /** The window mounted (again, under StrictMode). */
  start(): void {
    this.live = true;
  }

  /** The window unmounted: no pass starts from here on, kept or reserved. */
  dispose(): void {
    this.live = false;
    this.epoch += 1;
    this.deferred.clear();
    for (const slot of this.slots.values()) slot.pending = undefined;
    this.slots.clear();
  }

  private defer(key: string, read: Read, options: ReadOptions): void {
    this.deferred.set(key, { read, options: merge(options, this.deferred.get(key)?.options ?? options) });
    this.dirty.add(key);
  }

  private async run(key: string, slot: Slot, read: Read): Promise<void> {
    const epoch = this.epoch;
    const stopped = () => !this.live || this.epoch !== epoch;
    let trailing = false;
    let failed: { error: unknown } | undefined;
    while (slot.pending && !stopped()) {
      const next = slot.pending;
      slot.pending = undefined;
      if (next.automatic && this.writing()) {
        this.defer(key, read, next);
        continue;
      }
      if (next.automatic || next.recordCheck || trailing) {
        const visible = await this.visible().catch(() => false);
        if (stopped()) return;
        const later = waiting(slot);
        if (later) {
          // Asked for during the check: decide again, now, for both.
          slot.pending = merge(next, later);
          continue;
        }
        if (!visible) {
          this.dirty.add(key);
          continue;
        }
        if (next.automatic && this.writing()) {
          this.defer(key, read, next);
          continue;
        }
      }
      this.dirty.delete(key);
      this.deferred.delete(key);
      trailing = true;
      try {
        await read(next);
        failed = undefined;
      } catch (error) {
        failed = { error };
      }
    }
    if (failed && !stopped()) throw failed.error;
  }
}

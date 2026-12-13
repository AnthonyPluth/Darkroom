import { actGet } from "./act";

export type Loaded<T> = { kind: "loading" } | { kind: "ready"; data: T } | { kind: "error"; message: string };

function hidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

export class Loader<T> {
  current = $state.raw<Loaded<T>>({ kind: "loading" });

  private started = 0;
  private settled = 0;
  private barrier = 0;
  private polling = false;
  private running: AbortController[] = [];

  constructor(private readonly fetchAll: (signal: AbortSignal) => Promise<T>, private readonly applied: (data: T) => void = () => {}) {}

  load(quiet = false): Promise<void> {
    return this.run(quiet, true);
  }

  async poll(): Promise<void> {
    if (this.polling || hidden()) return;
    this.polling = true;
    try {
      await this.run(true, false);
    } finally {
      this.polling = false;
    }
  }

  every(ms: number, wanted: () => boolean = () => true): () => void {
    const tick = () => {
      if (wanted()) void this.poll();
    };
    const timer = setInterval(tick, ms);
    const shown = () => {
      if (!hidden()) tick();
    };
    if (typeof document !== "undefined") document.addEventListener("visibilitychange", shown);
    return () => {
      clearInterval(timer);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", shown);
      this.stop();
    };
  }

  stop(): void {
    const stopping = this.running;
    this.running = [];
    for (const controller of stopping) controller.abort();
  }

  private async run(quiet: boolean, explicit: boolean): Promise<void> {
    const order = ++this.started;
    if (explicit) this.barrier = order;
    if (!quiet) this.current = { kind: "loading" };
    const controller = new AbortController();
    this.running.push(controller);
    let message = "";
    const data = await actGet(() => this.fetchAll(controller.signal), { onError: (m) => (message = m) });
    this.running = this.running.filter((other) => other !== controller);
    if (controller.signal.aborted) return;
    if (order < this.settled || (!explicit && order < this.barrier)) return;
    this.settled = order;
    if (data !== null) this.applied(data);
    this.current = data === null ? { kind: "error", message } : { kind: "ready", data };
  }
}

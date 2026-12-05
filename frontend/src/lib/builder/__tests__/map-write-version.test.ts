import { describe, it, expect, beforeEach } from 'vitest';
import { vi } from 'vitest';
import {
  adoptMapWriteVersion,
  captureMapWriteBasis,
  forgetMapWriteVersion,
  mapWriteVersion,
  resetMapWriteVersions,
  runMapWrite,
  sameMapVersion,
} from '../map-write-version';
import { ApiError, apiFetch } from '@/api/client';
import { useAuthStore } from '@/stores/auth-store';

vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch: vi.fn(),
}));

const V1 = '2026-12-03T10:00:00.000001Z';
const V2 = '2026-12-03T10:00:05.000002Z';
const V3 = '2026-12-03T10:00:09.000003Z';

function gate() {
  let open!: () => void;
  const opened = new Promise<void>((resolve) => { open = resolve; });
  return { open, opened };
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

/** Builder map writes name the version their action was based on, one at a time per map. */
describe('map write version', () => {
  beforeEach(() => {
    resetMapWriteVersions();
    vi.mocked(apiFetch).mockReset();
  });

  it('passes the version the builder showed and keeps the one the write returns', async () => {
    adoptMapWriteVersion('map-1', V1);
    const sent: (string | undefined)[] = [];

    await runMapWrite('map-1', async (expected) => { sent.push(expected); return V2; }, (v) => v);
    await runMapWrite('map-1', async (expected) => { sent.push(expected); return V3; }, (v) => v);

    expect(sent).toEqual([V1, V2]);
    expect(mapWriteVersion('map-1')).toBe(V3);
  });

  it('sends nothing for a map the builder does not show', async () => {
    adoptMapWriteVersion('map-1', V1);
    forgetMapWriteVersion('map-1');
    let sent: string | undefined = 'unset';

    await runMapWrite('map-1', async (expected) => { sent = expected; return V2; }, (v) => v);

    expect(sent).toBeUndefined();
    expect(mapWriteVersion('map-1')).toBeUndefined();
  });

  it('keys a map by its id in any case', async () => {
    adoptMapWriteVersion('aaaaaaaa-0000-4000-8000-00000000000a', V1);
    let sent: string | undefined;

    await runMapWrite('AAAAAAAA-0000-4000-8000-00000000000A', async (expected) => { sent = expected; }, () => V2);

    expect(sent).toBe(V1);
  });

  it('fixes a queued action on the version before it, whatever a refetch says meanwhile', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const sent: (string | undefined)[] = [];
    const refused = runMapWrite('map-1', async (expected) => {
      sent.push(expected);
      await first.opened;
      throw new ApiError('stale', 409, { code: 'stale_write' });
    }, () => undefined);
    const queued = runMapWrite('map-1', async (expected) => { sent.push(expected); }, () => V3);

    await flush();
    adoptMapWriteVersion('map-1', V2);
    first.open();
    await expect(refused).rejects.toThrow('stale');
    await queued;

    expect(sent).toEqual([V1, V1]);
  });

  it('starts a write only after the earlier one settled, on the version it returned', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const order: string[] = [];
    const a = runMapWrite('map-1', async (expected) => {
      order.push(`first:${expected}`);
      await first.opened;
      return V2;
    }, (v) => v);
    const b = runMapWrite('map-1', async (expected) => { order.push(`second:${expected}`); }, () => V3);

    await flush();
    expect(order).toEqual([`first:${V1}`]);
    first.open();
    await Promise.all([a, b]);
    expect(order).toEqual([`first:${V1}`, `second:${V2}`]);
  });

  it('bases a map reopened while its last visit\'s write is in flight on the read it opened from', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const a = runMapWrite('map-1', async () => { await first.opened; return V2; }, (v) => v);
    await flush();
    forgetMapWriteVersion('map-1');
    adoptMapWriteVersion('map-1', V1);

    first.open();
    await a;
    expect(mapWriteVersion('map-1')).toBe(V1);
    let sent: string | undefined;
    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(sent).toBe(V1);
  });

  it('bases writes queued from a map reopened mid-write on its read, then on their own results', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const a = runMapWrite('map-1', async () => { await first.opened; return V2; }, (v) => v);
    await flush();
    forgetMapWriteVersion('map-1');
    adoptMapWriteVersion('map-1', V1);
    const basis = captureMapWriteBasis('map-1');
    const sent: (string | undefined)[] = [];
    const b = runMapWrite('map-1', async (expected) => { sent.push(expected); }, () => V3, basis);
    const c = runMapWrite('map-1', async (expected) => { sent.push(expected); }, () => undefined);

    first.open();
    await Promise.all([a, b, c]);

    expect(sent).toEqual([V1, V3]);
  });

  it('keeps the write\'s version for a builder that stayed open while it was in flight', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const a = runMapWrite('map-1', async () => { await first.opened; return V2; }, (v) => v);
    await flush();
    adoptMapWriteVersion('map-1', V1);

    first.open();
    await a;

    expect(mapWriteVersion('map-1')).toBe(V2);
  });

  it('bases the next action on the version shown while a refused write was in flight', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const refused = runMapWrite('map-1', async () => {
      await first.opened;
      throw new ApiError('stale', 409, { code: 'stale_write' });
    }, () => undefined);
    await flush();
    adoptMapWriteVersion('map-1', V2);

    first.open();
    await expect(refused).rejects.toThrow('stale');
    let sent: string | undefined;
    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(sent).toBe(V2);
  });

  it('bases a write queued behind a failing one on the version the builder showed when it was queued', async () => {
    const first = gate();
    const failing = runMapWrite('map-1', async () => {
      await first.opened;
      throw new Error('offline');
    }, () => undefined);
    await flush();
    adoptMapWriteVersion('map-1', V1);
    let sent: string | undefined;
    const queued = runMapWrite('map-1', async (expected) => { sent = expected; }, () => V2);

    first.open();
    await expect(failing).rejects.toThrow('offline');
    await queued;

    expect(sent).toBe(V1);
  });

  it('never bases a write on a version shown before this tab\'s own later write succeeded', async () => {
    const V0 = '2026-12-03T09:59:00.000001Z';
    adoptMapWriteVersion('map-1', V0);
    const first = gate();
    const a = runMapWrite('map-1', async () => { await first.opened; return V2; }, (v) => v);
    await flush();
    // The open builder shows V0 while A is in flight.
    adoptMapWriteVersion('map-1', V0);
    const sent: (string | undefined)[] = [];
    const b = runMapWrite('map-1', async (expected) => { sent.push(expected); throw new Error('503'); }, () => undefined);
    const c = runMapWrite('map-1', async (expected) => { sent.push(expected); }, () => V3);

    first.open();
    await a;
    await expect(b).rejects.toThrow('503');
    await c;

    expect(sent).toEqual([V2, V2]);
  });

  it('leaves the version of this tab\'s own success when a later write fails, not one shown before it', async () => {
    const V0 = '2026-12-03T09:59:00.000001Z';
    adoptMapWriteVersion('map-1', V0);
    const first = gate();
    const a = runMapWrite('map-1', async () => { await first.opened; return V2; }, (v) => v);
    await flush();
    adoptMapWriteVersion('map-1', V0);
    const b = runMapWrite('map-1', async () => { throw new Error('503'); }, () => undefined);

    first.open();
    await a;
    await expect(b).rejects.toThrow('503');

    expect(mapWriteVersion('map-1')).toBe(V2);
  });

  it('compares versions as instants, however UTC is spelled', () => {
    expect(sameMapVersion('not a date', 'not a date')).toBe(true);
    expect(sameMapVersion('2026-12-04T10:00:00.123456Z', '2026-12-04T10:00:00.123456+00:00')).toBe(true);
    expect(sameMapVersion('2026-12-04T10:00:00Z', '2026-12-04T10:00:00+00:00')).toBe(true);
    expect(sameMapVersion('2026-12-04T10:00:00.123456Z', '2026-12-04T10:00:00.123457Z')).toBe(false);
  });

  it('takes the version the builder shows as given, even an earlier one', async () => {
    adoptMapWriteVersion('map-1', V2);
    adoptMapWriteVersion('map-1', V1);
    expect(mapWriteVersion('map-1')).toBe(V1);
  });

  it('does not send a queued write once another sign-in replaced its session', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const a = runMapWrite('map-1', async () => { await first.opened; return V2; }, (v) => v);
    let sent = false;
    const b = runMapWrite('map-1', async () => { sent = true; }, () => V3);
    await flush();

    useAuthStore.setState((state) => ({ sessionEpoch: state.sessionEpoch + 1 }));
    first.open();
    await a;

    await expect(b).rejects.toMatchObject({ status: 401, unconfirmed: true });
    expect(sent).toBe(false);
  });

  it('keeps the queue moving after a failed write', async () => {
    const failed = runMapWrite('map-1', async () => { throw new Error('offline'); }, () => undefined);
    await expect(failed).rejects.toThrow('offline');
    await expect(runMapWrite('map-1', async () => 'ok', () => undefined)).resolves.toBe('ok');
  });
  it('sends a delayed action on the version shown when the user took it, not one a later read brought', async () => {
    adoptMapWriteVersion('map-1', V1);
    const basis = captureMapWriteBasis('map-1');
    adoptMapWriteVersion('map-1', V2);
    let sent: string | undefined;

    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3, basis);

    expect(sent).toBe(V1);
  });

  it('sends a delayed action on its basis after the builder left the map', async () => {
    adoptMapWriteVersion('map-1', V1);
    const basis = captureMapWriteBasis('map-1');
    forgetMapWriteVersion('map-1');
    let sent: string | undefined;

    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V2, basis);

    expect(sent).toBe(V1);
  });

  it("chains a later step of an action on this tab's own write since, after the builder left", async () => {
    adoptMapWriteVersion('map-1', V1);
    const basis = captureMapWriteBasis('map-1');
    const sent: (string | undefined)[] = [];
    await runMapWrite('map-1', async (expected) => { sent.push(expected); }, () => V2, basis);
    forgetMapWriteVersion('map-1');

    await runMapWrite('map-1', async (expected) => { sent.push(expected); }, () => V3, basis);

    expect(sent).toEqual([V1, V2]);
  });

  it('does not send an action without a version once the builder left the map', async () => {
    adoptMapWriteVersion('map-1', V1);
    const basis = captureMapWriteBasis('map-1');
    vi.mocked(apiFetch).mockRejectedValueOnce(new Error('offline'));
    await runMapWrite('map-1', async () => {}, () => undefined, basis);
    forgetMapWriteVersion('map-1');
    const write = vi.fn(async () => {});

    await expect(runMapWrite('map-1', write, () => V2, basis)).rejects.toThrow();

    expect(write).not.toHaveBeenCalled();
  });

  it('reads the version after a write whose answer names none, and bases the next write on it', async () => {
    adoptMapWriteVersion('map-1', V1);
    vi.mocked(apiFetch).mockResolvedValueOnce({ id: 'map-1', updated_at: V2 });
    let sent: string | undefined;

    await runMapWrite('map-1', async () => {}, () => undefined);
    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(apiFetch).toHaveBeenCalledWith('/maps/map-1');
    expect(sent).toBe(V2);
  });

  it("ignores a read that arrived before this tab's own write succeeded", async () => {
    adoptMapWriteVersion('map-1', V1);
    const readBeforeWrite = Date.now() - 1000;
    await runMapWrite('map-1', async () => {}, () => V2);

    adoptMapWriteVersion('map-1', V1, readBeforeWrite);

    expect(mapWriteVersion('map-1')).toBe(V2);
  });

  it("does not fall back past this tab's own success to a read that predates it", async () => {
    adoptMapWriteVersion('map-1', V1);
    const readBeforeWrite = Date.now() - 1000;
    await runMapWrite('map-1', async () => {}, () => V2);
    const first = gate();
    const failing = runMapWrite('map-1', async () => {
      await first.opened;
      throw new Error('503');
    }, () => undefined);
    await flush();
    adoptMapWriteVersion('map-1', V1, readBeforeWrite);

    first.open();
    await expect(failing).rejects.toThrow('503');

    expect(mapWriteVersion('map-1')).toBe(V2);
  });
  it('reads the version again before the next write when the read after a versionless write failed', async () => {
    adoptMapWriteVersion('map-1', V1);
    vi.mocked(apiFetch)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ id: 'map-1', updated_at: V2 });
    let sent: string | undefined;

    await runMapWrite('map-1', async () => {}, () => undefined);
    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(sent).toBe(V2);
  });

  it('does not send a write without a version when neither read succeeds, and sends a later one once a read does', async () => {
    adoptMapWriteVersion('map-1', V1);
    vi.mocked(apiFetch)
      .mockRejectedValueOnce(new Error('offline'))
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ id: 'map-1', updated_at: V2 });
    await runMapWrite('map-1', async () => {}, () => undefined);
    const refused = vi.fn(async () => {});

    await expect(runMapWrite('map-1', refused, () => V3)).rejects.toThrow();
    let sent: string | undefined;
    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(refused).not.toHaveBeenCalled();
    expect(sent).toBe(V2);
  });
  it('reads the version first, not from an older cached read, while the read after a versionless write is owed', async () => {
    adoptMapWriteVersion('map-1', V1);
    const readBeforeWrite = Date.now() - 1000;
    vi.mocked(apiFetch)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ id: 'map-1', updated_at: V2 });
    await runMapWrite('map-1', async () => {}, () => undefined);

    adoptMapWriteVersion('map-1', V1, readBeforeWrite);
    let sent: string | undefined;
    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(sent).toBe(V2);
  });
  it('keeps a version read before a write that then failed, for the write after it', async () => {
    adoptMapWriteVersion('map-1', V1);
    vi.mocked(apiFetch)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ id: 'map-1', updated_at: V2 });
    await runMapWrite('map-1', async () => {}, () => undefined);
    const sent: (string | undefined)[] = [];
    await expect(runMapWrite('map-1', async (expected) => {
      sent.push(expected);
      throw new ApiError('Service Unavailable', 503);
    }, () => undefined)).rejects.toThrow();

    await runMapWrite('map-1', async (expected) => { sent.push(expected); }, () => V3);

    expect(sent).toEqual([V2, V2]);
  });

  it('bases the write after a failed delayed action on the version the builder shows, not its older basis', async () => {
    adoptMapWriteVersion('map-1', V1);
    const basis = captureMapWriteBasis('map-1');
    adoptMapWriteVersion('map-1', V2);
    await expect(runMapWrite('map-1', async () => {
      throw new ApiError('Service Unavailable', 503);
    }, () => undefined, basis)).rejects.toThrow();
    let sent: string | undefined;

    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(sent).toBe(V2);
  });

  it('does not send a write once another sign-in replaced its session during the read before it', async () => {
    adoptMapWriteVersion('map-1', V1);
    vi.mocked(apiFetch).mockRejectedValueOnce(new Error('offline'));
    await runMapWrite('map-1', async () => {}, () => undefined);
    vi.mocked(apiFetch).mockImplementationOnce(async () => {
      useAuthStore.setState((state) => ({ sessionEpoch: state.sessionEpoch + 1 }));
      return { id: 'map-1', updated_at: V2 };
    });
    const write = vi.fn(async () => {});

    await expect(runMapWrite('map-1', write, () => V3)).rejects.toMatchObject({ status: 401, unconfirmed: true });
    expect(write).not.toHaveBeenCalled();
  });

  it("takes a reopened map's version from the read it opens with, even one older than this tab's last write", async () => {
    adoptMapWriteVersion('map-1', V1);
    const readBeforeWrite = Date.now() - 1000;
    await runMapWrite('map-1', async () => {}, () => V2);
    forgetMapWriteVersion('map-1');

    adoptMapWriteVersion('map-1', V1, readBeforeWrite);

    expect(mapWriteVersion('map-1')).toBe(V1);
  });
});

import { describe, it, expect, beforeEach } from 'vitest';
import {
  adoptMapWriteVersion,
  forgetMapWriteVersion,
  mapWriteVersion,
  resetMapWriteVersions,
  runMapWrite,
  sameMapVersion,
} from '../map-write-version';
import { ApiError } from '@/api/client';
import { useAuthStore } from '@/stores/auth-store';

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
  beforeEach(() => resetMapWriteVersions());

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

  it('bases a reopened map on the write its last visit left in flight', async () => {
    adoptMapWriteVersion('map-1', V1);
    const first = gate();
    const a = runMapWrite('map-1', async () => { await first.opened; return V2; }, (v) => v);
    await flush();
    forgetMapWriteVersion('map-1');
    adoptMapWriteVersion('map-1', V1);

    first.open();
    await a;
    let sent: string | undefined;
    await runMapWrite('map-1', async (expected) => { sent = expected; }, () => V3);

    expect(sent).toBe(V2);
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
    // The builder reopens the map while A is in flight and shows V0.
    forgetMapWriteVersion('map-1');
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
    forgetMapWriteVersion('map-1');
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
});

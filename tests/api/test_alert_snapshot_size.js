import { afterAll, beforeAll, describe, expect, it } from '@jest/globals';
import fs from 'fs/promises';
import os from 'os';
import path from 'path';
import request from 'supertest';
import { createApp } from '../../src/api/app.js';

const LARGE = '20261223-140128';
const OVERSIZED = '20261223-140234';
const MIB = 1024 * 1024;

// The shape of the 2026-12-23 feed: 600 alerts, about 200 vertices each.
function nationalAlerts() {
  return Array.from({ length: 600 }, (_, index) => ({
    id: `urn:oid:2.49.0.1.840.0.${index}.001.1`,
    name: 'Winter Weather Advisory',
    severity: 'Moderate',
    geometry: {
      type: 'Polygon',
      coordinates: [Array.from({ length: 205 }, (__, step) => [-124.1234 + step * 0.01, 25.4321 + index * 0.01])],
    },
  }));
}

describe('official alert snapshot size through the real API and catalog', () => {
  let app;
  let baseDir;
  const alerts = nationalAlerts();

  beforeAll(async () => {
    baseDir = await fs.mkdtemp(path.join(os.tmpdir(), 'alert-snapshot-size-'));
    const directory = path.join(baseDir, 'data', 'Alerts', 'official', 'timestamps');
    await fs.mkdir(directory, { recursive: true });
    // Indented, as releases before 3.2.1 wrote it, so files already on disk are covered.
    const padded = JSON.stringify({ timestamp: LARGE, count: alerts.length, alerts }, null, 2);
    expect(Buffer.byteLength(padded)).toBeGreaterThan(8 * MIB);
    await fs.writeFile(path.join(directory, `${LARGE}.json`), padded);
    await fs.writeFile(path.join(directory, `${OVERSIZED}.json`), '{}');
    await fs.truncate(path.join(directory, `${OVERSIZED}.json`), 32 * MIB + 1);
    ({ app } = await createApp({ env: { EDGEWARN_BASE_DIR: baseDir, RATE_LIMIT_MAX_SEC: '0', RATE_LIMIT_MAX_MIN: '0' }, argv: [] }));
  });

  afterAll(async () => { if (baseDir) await fs.rm(baseDir, { recursive: true, force: true }); });

  it('serves a national-scale snapshot with every alert', async () => {
    const response = await request(app).get(`/api/v3/alert-snapshots/${LARGE}?source=official`).expect(200);
    expect(response.body.data.alerts).toEqual(alerts);
  });

  it('still refuses a snapshot over the configured limit', async () => {
    const response = await request(app).get(`/api/v3/alert-snapshots/${OVERSIZED}?source=official`).expect(503);
    expect(response.body.code).toBe('INVALID_ARTIFACT');
  });
});

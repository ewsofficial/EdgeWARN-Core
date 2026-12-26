import fs from 'fs/promises';
import os from 'os';
import path from 'path';
import request from 'supertest';
import { createApp } from '../../src/api/app.js';

const LIST = '/api/v3/modules/hailnet/grids/prob';

describe('CTAM module grids', () => {
  let baseDir;
  let app;
  const write = async (relative, content) => {
    const target = path.join(baseDir, relative);
    await fs.mkdir(path.dirname(target), { recursive: true });
    await fs.writeFile(target, content);
  };
  const index = (timestamps, grid = 'prob') => write(`data/ctam/public/grids/hailnet/${grid}/index.json`, JSON.stringify({ timestamps, lastUpdated: '2026-08-05T12:00:05+00:00' }));
  const file = (timestamp) => `data/ctam/public/grids/hailnet/prob/${timestamp}.bin.gz`;

  beforeEach(async () => {
    baseDir = await fs.mkdtemp(path.join(os.tmpdir(), 'ctam-grids-'));
    await fs.mkdir(path.join(baseDir, 'gui'), { recursive: true });
    await write('state/realtime/services/edgewarn.json', JSON.stringify({ schema_version: 1, service: 'edgewarn', pid: 1, run_id: 'test', updated_at: new Date().toISOString(), last_successful_activity: new Date().toISOString(), phase: 'cycling', degraded_children: [] }));
    await index(['20260805-115800', '20260805-120000']);
    ({ app } = await createApp({ env: { EDGEWARN_BASE_DIR: baseDir, RATE_LIMIT_MAX_SEC: '0', RATE_LIMIT_MAX_MIN: '0' }, argv: [] }));
  });
  afterEach(async () => fs.rm(baseDir, { recursive: true, force: true }));

  it('lists scans newest first and pages them like the other collections', async () => {
    const all = await request(app).get(LIST).expect(200).expect('Cache-Control', 'public, max-age=5');
    expect(all.body).toEqual({ data: ['20260805-120000', '20260805-115800'], meta: { nextCursor: null } });
    const first = await request(app).get(`${LIST}?limit=1`).expect(200);
    expect(first.body.meta.nextCursor).toBe('20260805-120000');
    const second = await request(app).get(`${LIST}?limit=1&cursor=20260805-120000`).expect(200);
    expect(second.body).toEqual({ data: ['20260805-115800'], meta: { nextCursor: null } });
    await request(app).get(`${LIST}?limit=0`).expect(400);
    await request(app).get(`${LIST}?other=1`).expect(400);
  });

  it('returns an empty list for a declared grid without scans and 404 for an unknown one', async () => {
    await index([], 'quiet');
    expect((await request(app).get('/api/v3/modules/hailnet/grids/quiet').expect(200)).body.data).toEqual([]);
    await request(app).get('/api/v3/modules/hailnet/grids/ghost').expect(404).expect('Content-Type', /problem\+json/);
    await request(app).get('/api/v3/modules/ghost/grids/prob').expect(404);
  });

  it('serves the file unchanged with an ETag and immutable caching', async () => {
    // Highly compressible, so a compression pass would show.
    const payload = Buffer.alloc(20_000, 1);
    await write(file('20260805-120000'), payload);
    const url = `${LIST}/20260805-120000`;
    const response = await request(app).get(url).set('Accept-Encoding', 'gzip').expect(200)
      .expect('Content-Type', 'application/octet-stream').expect('Content-Length', '20000')
      .expect('Cache-Control', 'public, max-age=31536000, immutable');
    expect(response.headers['content-encoding']).toBeUndefined();
    expect(Buffer.compare(response.body, payload)).toBe(0);
    await request(app).get(url).set('If-None-Match', response.headers.etag).expect(304);
    await request(app).head(url).expect(200).expect('Content-Length', '20000');
    await request(app).post(url).expect(405).expect('Allow', 'GET, HEAD');
    await request(app).get(`${url}?limit=1`).expect(400);
  });

  it('answers 404 for an unknown time and for files of a grid that is no longer declared', async () => {
    await request(app).get(`${LIST}/20260805-110000`).expect(404);
    await write(file('20260805-120000'), 'x');
    await fs.rm(path.join(baseDir, 'data/ctam/public/grids/hailnet/prob/index.json'));
    await request(app).get(`${LIST}/20260805-120000`).expect(404);
  });

  it('answers 404 for a file that the index does not list', async () => {
    await write(file('20260805-115600'), 'x');
    await request(app).get(`${LIST}/20260805-115600`).expect(404).expect('Content-Type', /problem\+json/);
  });

  it('rejects malformed identifiers and never leaves the grid directory', async () => {
    await request(app).get(`${LIST}/not-a-time`).expect(400);
    await request(app).get(`${LIST}/20261399-120000`).expect(400);
    await request(app).get('/api/v3/modules/hailnet/grids/Prob').expect(400);
    for (const bad of ['%2e%2e', '%2e%2e%2f%2e%2e', 'a%2Fb', '%00']) {
      await request(app).get(`/api/v3/modules/hailnet/grids/${bad}`).expect((res) => expect([400, 404]).toContain(res.status));
      await request(app).get(`/api/v3/modules/${bad}/grids/prob`).expect((res) => expect([400, 404]).toContain(res.status));
    }
  });

  it('answers 503 for a malformed index and leaves the other grids and modules working', async () => {
    await write('data/ctam/public/grids/hailnet/broken/index.json', '{"timestamps": ["../../secret"]}');
    expect((await request(app).get('/api/v3/modules/hailnet/grids/broken').expect(503)).body.code).toBe('INVALID_ARTIFACT');
    await request(app).get(LIST).expect(200);
    await request(app).get('/api/v3/modules').expect(200);
  });

  it('requires the edgewarn service', async () => {
    await fs.rm(path.join(baseDir, 'state/realtime/services/edgewarn.json'));
    for (const url of [LIST, `${LIST}/20260805-120000`]) {
      expect((await request(app).get(url).expect(503)).body.code).toBe('SERVICE_NOT_ENABLED');
    }
  });

  it('does not take over a public route whose id is grids', async () => {
    const href = '/api/v3/modules/hailnet';
    await write('data/ctam/public/registry.json', JSON.stringify({ schema_version: 1, modules: [{ id: 'hailnet', name: 'HailNet', version: '1.0.0', href, routes: [{ id: 'grids', description: 'JSON', href: `${href}/grids`, available: true }] }] }));
    await write('data/ctam/public/modules/hailnet/grids.json', JSON.stringify({ schema_version: 1, module_id: 'hailnet', module_version: '1.0.0', route_id: 'grids', cycle_id: '20260805-120000', published_at: '2026-08-05T12:00:05Z', data: { ok: true } }));
    expect((await request(app).get(`${href}/grids`).expect(200)).body.data).toEqual({ ok: true });
  });
});

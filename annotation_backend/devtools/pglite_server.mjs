// LOCAL DEVELOPMENT/TESTING ONLY. Never deploy.
//
// Runs PGlite (PostgreSQL 17.5 compiled to WebAssembly) behind a PostgreSQL
// wire-protocol socket on 127.0.0.1, so the Python admin scripts, tests and
// devtools/fake_supabase.py can use it like any PostgreSQL server:
//   postgresql://postgres@127.0.0.1:<port>/postgres?sslmode=disable
//
// Caveats (documented in annotation_backend/README.md):
//  * PGlite is a single backend. pglite-socket multiplexes client connections
//    and runs whole transactions one at a time, so true parallel row locking
//    is NOT exercised here; run the concurrency test against real PostgreSQL
//    (e.g. `supabase start`) as well.
//  * Session-level settings are shared between connections: always use
//    SET LOCAL / set_config(..., true) inside transactions.
//  * Outside a transaction, the multiplexer may interleave wire-protocol
//    messages from different connections. Extended-protocol statements
//    (Parse/Bind/Execute/Sync) can then receive another connection's reply,
//    so clients must send single-message statements: all Python code here
//    uses psycopg's ClientCursor (client-side parameter binding).
//
// Usage: node pglite_server.mjs [--port 54342] [--data-dir DIR]
//   Without --data-dir (or ATLAS_PGLITE_DATA_DIR) the database is in memory.
//   Keep any data dir OUTSIDE Dropbox/OneDrive-synchronised folders.
import { PGlite } from '@electric-sql/pglite';
import { PGLiteSocketServer } from '@electric-sql/pglite-socket';

function arg(name, fallback) {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

const port = Number(arg('--port', process.env.ATLAS_PGLITE_PORT || '54342'));
const dataDir = arg('--data-dir', process.env.ATLAS_PGLITE_DATA_DIR || '');

const db = await PGlite.create(dataDir ? { dataDir } : {});
const server = new PGLiteSocketServer({ db, port, host: '127.0.0.1', maxConnections: 32 });
await server.start();
const version = (await db.query('select version() as v')).rows[0].v.split(' on ')[0];
console.log(`[pglite] ${version} listening on 127.0.0.1:${port} (${dataDir ? 'data dir ' + dataDir : 'in-memory'})`);
console.log('[pglite] LOCAL TESTING ONLY - fictional data only.');

async function shutdown() {
  try { await server.stop(); } catch { /* ignore */ }
  try { await db.close(); } catch { /* ignore */ }
  process.exit(0);
}
process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);

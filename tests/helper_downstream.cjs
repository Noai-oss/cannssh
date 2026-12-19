// Exercise methods extracted from the actual bundle, using Node's real streams.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const net = require('node:net');
const vm = require('node:vm');
const { Writable } = require('node:stream');
const { once } = require('node:events');
const { setImmediate: nextTick } = require('node:timers/promises');

const source = fs.readFileSync(process.argv[2], 'utf8');
function extract(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a);
  assert(a >= 0 && b > a, 'Expected helper methods');
  return source.slice(a, b);
}
const methods = vm.runInNewContext('({' +
  extract('_onDataMessage(e){', '_onMessage(e){') + ',' +
  extract('_onSocketDrain(e,r,n){', '_onSocketClose(e,r,n,i,s,a){') + '})',
  { Ap: 255, kp: 32 * 1024 * 1024, B: { info() {} } });

function forwarding(sinks) {
  const pair = { connections: new Map(), downstreamStates: new Map() };
  const context = {
    pairs: new Map([['22222-22', pair]]),
    _pairsKey: (a, b) => `${a}-${b}`,
    cleanupConn(p, id) { p.connections.delete(id); p.downstreamStates.delete(id); },
  };
  sinks.forEach((sink, id) => {
    pair.connections.set(id, sink);
    pair.downstreamStates.set(id, { paused: false, queue: [], queuedBytes: 0 });
    sink.on('drain', () => methods._onSocketDrain.call(context, pair, id, sink));
  });
  return {
    state: id => pair.downstreamStates.get(id),
    send(id, data) {
      methods._onDataMessage.call(context, {
        dstPort: 22222, srcPort: 22, identifier: id, operation: 255, data,
      });
    },
  };
}

class GatedSink extends Writable {
  constructor() { super({ highWaterMark: 1 }); this.chunks = []; this.callbacks = []; }
  _write(chunk, encoding, callback) { this.chunks.push(Buffer.from(chunk)); this.callbacks.push(callback); }
  async release() { this.callbacks.shift()(); await nextTick(); }
}

async function queuedWrites() {
  const sink = new GatedSink();
  const hub = forwarding([sink]);
  try {
    const chunks = ['first', 'second', 'third'].map(s => Buffer.from(s));
    chunks.forEach(chunk => hub.send(0, chunk));
    assert.equal(hub.state(0).queuedBytes, chunks[1].length + chunks[2].length,
      'The first write(false) must not enqueue an already accepted chunk');
    await sink.release();
    assert.equal(hub.state(0).queuedBytes, chunks[2].length,
      'A queued chunk must be consumed even if its write returns false');
    await sink.release();
    await sink.release();
    assert.equal(hub.state(0).paused, false);
    assert.equal(hub.state(0).queue.length, 0);
    assert.equal(hub.state(0).queuedBytes, 0);
    assert.deepEqual(Buffer.concat(sink.chunks), Buffer.concat(chunks));
    hub.send(0, Buffer.from('after-drain'));
    await sink.release();
    assert.equal(Buffer.concat(sink.chunks).toString(), 'firstsecondthirdafter-drain');
  } finally { sink.destroy(); }
}

async function tcpIsolation() {
  const server = net.createServer();
  const clients = [], sinks = [];
  try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    for (let id = 0; id < 2; id++) {
      const accepted = once(server, 'connection');
      const client = net.connect(server.address().port, '127.0.0.1');
      clients.push(client);
      sinks.push((await accepted)[0]);
    }
    const hub = forwarding(sinks);
    const received = [[], []];
    const ended = clients.map((client, id) => {
      client.on('data', chunk => received[id].push(Buffer.from(chunk)));
      return once(client, 'end');
    });
    clients[0].pause();
    const expected = [[], []];
    // A 4 MiB burst into a paused TCP reader reliably exceeds the socket buffer.
    for (let n = 0; n < 64; n++) {
      const chunk = Buffer.alloc(65519, n);
      expected[0].push(chunk);
      hub.send(0, chunk);
    }
    assert(hub.state(0).paused, 'Test must exercise actual TCP backpressure');
    assert(hub.state(0).queuedBytes > 0, 'Test must drain pending chunks');
    expected[1].push(Buffer.from('other session still responds'));
    hub.send(1, expected[1][0]);
    sinks[1].end();
    await ended[1];
    assert.deepEqual(Buffer.concat(received[1]), Buffer.concat(expected[1]));
    assert(hub.state(0).paused, 'The fast session must finish while the slow one is paused');
    sinks[0].on('drain', () => { if (!hub.state(0).paused) sinks[0].end(); });
    clients[0].resume();
    await ended[0];
    assert.deepEqual(Buffer.concat(received[0]), Buffer.concat(expected[0]));
    assert.equal(hub.state(0).queuedBytes, 0);
    return expected.map(chunks => Buffer.concat(chunks).length);
  } finally {
    clients.concat(sinks).forEach(socket => socket.destroy());
    server.close();
  }
}

const timeout = setTimeout(() => {
  console.error('Helper downstream regression timed out'); process.exit(1);
}, 10000);
(async () => {
  await queuedWrites();
  const bytes = await tcpIsolation();
  console.log(JSON.stringify({ queuedWrites: 'pass', concurrentTcpBytes: bytes }));
})().catch(error => { console.error(error.message); process.exitCode = 1; })
  .finally(() => clearTimeout(timeout));

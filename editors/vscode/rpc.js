'use strict';

const { spawn } = require('node:child_process');
const { EventEmitter } = require('node:events');

// Byte limits include newlines, as on the Indiecode RPC wire.
const MAX_REQUEST = 1024 * 1024;
const MAX_RESPONSE = 8 * 1024 * 1024;
const FINISHED = new Set(['done', 'error', 'aborted', 'ack', 'status', 'closed']);
const RESUME_ID = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;

class Connection extends EventEmitter {
  constructor(executable, cwd, { plan = true, resume } = {}) {
    super();
    this.active = null;
    this.pending = new Map();
    this.sequence = 0;
    this.part = Buffer.alloc(0);
    this.session = null;
    this.failure = null;
    this.disposed = false;
    const args = ['--rpc', '--no-extensions', '--cwd', cwd];
    if (plan) args.push('--plan');
    if (resume !== undefined && resume !== null) {
      if (typeof resume !== 'string' || !RESUME_ID.test(resume)) {
        throw new Error('Invalid Indiecode session ID');
      }
      args.push(`--resume=${resume}`);
    }
    this.child = spawn(executable, args, { cwd, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] });
    this.ready = new Promise((resolve, reject) => {
      this.resolveReady = resolve;
      this.rejectReady = reject;
    });
    this.ready.catch(() => {});
    this.startup = setTimeout(() => this.fail(new Error('Indiecode did not become ready within 15 seconds')), 15000);
    this.child.stdout.on('data', chunk => this.receive(chunk));
    this.child.stderr.setEncoding('utf8');
    this.child.stderr.on('data', chunk => this.emit('log', chunk));
    this.child.stdin.on('error', error => this.fail(error));
    this.child.on('error', error => this.fail(error));
    this.child.on('close', (code, signal) => {
      this.fail(new Error(`Indiecode exited (${signal || code})`));
      this.emit('closed');
    });
  }

  receive(chunk) {
    if (this.failure) return;
    let start = 0;
    for (let end = chunk.indexOf(10); end !== -1; end = chunk.indexOf(10, start)) {
      if (this.part.length + end - start + 1 > MAX_RESPONSE) {
        this.fail(new Error('Indiecode response exceeds 8 MiB'));
        return;
      }
      const line = Buffer.concat([this.part, chunk.subarray(start, end)]).toString('utf8').trim();
      this.part = Buffer.alloc(0);
      start = end + 1;
      if (line) this.handleLine(line);
      if (this.failure) return;
    }
    if (this.part.length + chunk.length - start > MAX_RESPONSE) {
      this.fail(new Error('Indiecode response exceeds 8 MiB'));
      return;
    }
    this.part = Buffer.concat([this.part, chunk.subarray(start)]);
  }

  handleLine(line) {
    let packet;
    try {
      packet = JSON.parse(line);
    } catch {
      this.emit('log', `${line}\n`);
      return;
    }
    if (!packet || typeof packet !== 'object') return;
    if (packet.type === 'ready') {
      if (this.session || packet.protocol !== 1 || typeof packet.session_id !== 'string') {
        this.fail(new Error('Unexpected Indiecode RPC handshake'));
        return;
      }
      this.session = packet.session_id;
      clearTimeout(this.startup);
      this.resolveReady(packet);
      return;
    }
    const request = this.pending.get(packet.id);
    if (!request) {
      if (packet.type === 'error') this.emit('log', `${packet.error || 'Indiecode RPC error'}\n`);
      return;
    }
    if (packet.type === 'event') {
      this.emit('event', packet.event);
    } else if (FINISHED.has(packet.type)) {
      this.pending.delete(packet.id);
      if (this.active === packet.id) this.active = null;
      if (packet.type === 'error') request.reject(new Error(packet.error || packet.reason || 'Indiecode turn failed'));
      else request.resolve(packet);
    }
  }

  async request(method, fields = {}) {
    await this.ready;
    if (this.failure || this.disposed) throw this.failure || new Error('Indiecode session is closed');
    if (method === 'prompt' && this.active !== null) throw new Error('An Indiecode prompt is already running');
    const id = ++this.sequence;
    const line = `${JSON.stringify({ ...fields, id, method })}\n`;
    if (Buffer.byteLength(line) > MAX_REQUEST) throw new Error('Indiecode request exceeds 1 MiB');
    if (method === 'prompt') this.active = id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.child.stdin.write(line);
    });
  }

  control(method, text) {
    if (this.active === null) throw new Error('No Indiecode prompt is running');
    return this.request(method, { target: this.active, text });
  }

  fail(error) {
    if (this.failure) return;
    this.failure = error;
    clearTimeout(this.startup);
    this.rejectReady(error);
    this.terminate();
    for (const request of this.pending.values()) request.reject(error);
    this.pending.clear();
    this.active = null;
  }

  terminate() {
    if (this.disposed) return;
    this.disposed = true;
    if (this.active !== null && this.child.stdin.writable) {
      this.child.stdin.write(`${JSON.stringify({ id: ++this.sequence, method: 'abort', target: this.active })}\n`);
    }
    this.child.stdin.end();
    if (!this.child.pid || this.child.exitCode !== null || this.child.signalCode !== null) return;
    const timer = setTimeout(() => this.child.kill('SIGKILL'), 3000);
    timer.unref();
    this.child.once('close', () => clearTimeout(timer));
  }
}

module.exports = { Connection };

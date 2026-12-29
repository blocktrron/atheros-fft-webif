// Serves the page on the AP itself. Loaded by agent.uc, which controls the radios. This does the
// same as spectrum.py, but only for mt76: there the browser does all the work with the samples.
import * as fs from 'fs';
import * as socket from 'socket';
import * as uloop from 'uloop';
import { sha1 } from 'digest';

const BLOCKS80 = [5180, 5260, 5500, 5580, 5660, 5745], BLOCKS160 = [5180, 5500];  // lowest channels
const PAIRS = [5180, 5220, 5260, 5300, 5500, 5540, 5580, 5620, 5660, 5745, 5785];
const DF = 0.3125, BINS = { HT20: 64, 'HT40+': 128, 'HT40-': 128, '80MHz': 256, '160MHz': 512 };
const FILES = { '/': [ 'index.html', 'text/html' ], '/iq.js': [ 'iq.js', 'text/javascript' ] };
const TEXT = 1, BINARY = 2, CLOSE = 8, PING = 9, PONG = 10;  // WebSocket

let radios = [], clients = [], error, model = '', stop_at;
let execute;  // runs a command on a radio, returns an error or null

// --- radios ---
function block(blocks, n, freq) {
	return filter(blocks, (b) => freq >= b && freq < b + 20 * n && (freq - b) % 20 == 0)[0];
}

function has_all(freqs, first, n) {
	for (let i = 0; i < n; i++)
		if (!(first + 20 * i in freqs)) return false;
	return true;
}

// Translates the tuning chosen in the page to [ [ freq, width ], ... ] the radio supports
function steps_for(tune, info) {
	let steps = [], left = info.freqs;
	function take(freq, n, width) {
		if (!has_all(left, freq, n)) return;
		left = filter(left, (f) => f < freq || f >= freq + 20 * n);
		push(steps, [ freq, width ]);
	}
	if (tune == 'sweep2') {
		let hi = max(0, ...filter(left, (f) => f <= 2472));
		steps = filter([ [ 2412, 'HT40+' ], [ hi, 'HT40-' ] ], (s) => s[0] in left);
	} else if (tune == 'sweep5') {
		// a channel change takes much longer than sampling, so use few of them
		left = filter(left, (f) => f > 5000);
		if (info.bw160) for (let f in BLOCKS160) take(f, 8, '160MHz');
		if (info.vht) for (let f in BLOCKS80) take(f, 4, '80MHz');
		for (let f in PAIRS) take(f, 2, 'HT40+');
		for (let f in [ ...left ]) take(f, 1, 'HT20');
	} else {
		let m = match(tune, /^([0-9]{4}):(HT20|HT40\+|HT40-|80MHz|160MHz)$/), f = m && +m[1], b;
		if (m && f in left && (m[2] == '80MHz'
				? info.vht && (b = block(BLOCKS80, 4, f)) && has_all(left, b, 4) : m[2] == '160MHz'
				? info.bw160 && (b = block(BLOCKS160, 8, f)) && has_all(left, b, 8) : true))
			steps = [ [ f, m[2] ] ];
	}
	if (!length(steps)) die(`channel not available: ${tune}`);
	return sort(steps, (a, b) => a[0] - b[0]);
}

function grid(steps) {
	let from, to;
	for (let s in steps) {
		let half = BINS[s[1]] * DF / 2, centre = s[0] + (
			s[1] == '160MHz' ? block(BLOCKS160, 8, s[0]) + 70 - s[0] :
			s[1] == '80MHz' ? block(BLOCKS80, 4, s[0]) + 30 - s[0] :
			{ HT20: 0, 'HT40+': 10, 'HT40-': -10 }[s[1]]);
		from = min(from ?? 1e6, centre - half);
		to = max(to ?? 0, centre + half);
	}
	return { f0: from, df: DF, n: int((to - from) / DF), steps, sweep: length(steps) > 1 };
}

// An interface in use pins the channel unless the user takes over the radio
function plan(r) {
	let b = r.busy;
	if (!b || r.cfg.takeover) return steps_for(r.cfg.tune, r.info);
	if (!b.freq) return [];
	return [ [ b.freq, b.width <= 20 ? 'HT20' :
		b.width >= 160 && block(BLOCKS160, 8, b.freq) ? '160MHz' :
		b.width >= 80 && block(BLOCKS80, 4, b.freq) ? '80MHz' :
		b.center > b.freq ? 'HT40+' : 'HT40-' ] ];
}

function configure(r, c) {
	let cfg = { ...r.cfg };
	if ('tune' in c) steps_for(cfg.tune = `${c.tune}`, r.info);
	if ('period' in c) cfg.period = min(255, max(10, int(c.period) || 0));
	if ('dwell' in c) cfg.dwell = min(1000, max(40, int(c.dwell) || 0));
	for (let k in [ 'on', 'takeover' ])
		if (k in c) cfg[k] = !!c[k];
	r.cfg = cfg;
}

// --- browsers ---
function flush(c) {
	while (length(c.out)) {
		let n = c.sock.send(c.out[0], socket.MSG_DONTWAIT);
		if (!n) return;  // tick() tries again
		c.sent_at = time();
		if (n < length(c.out[0])) c.out[0] = substr(c.out[0], n);
		else shift(c.out);
	}
}

function frame(op, data) {
	let n = length(data);
	return chr(0x80 | op) + (n < 126 ? chr(n) : n < 65536 ? chr(126, n >> 8, n & 255) :
		chr(127, 0, 0, 0, 0, n >> 24, (n >> 16) & 255, (n >> 8) & 255, n & 255)) + data;
}

function queue(c, data) {
	if (!length(c.out)) c.sent_at = time();
	push(c.out, data);
	flush(c);
}

function publish() {
	let s = frame(TEXT, sprintf('%J', { type: 'state', connected: true, demo: false, error, model,
		radios: map(radios, (r) => ({ ...r.info, usable: r.usable, cfg: r.cfg, busy: r.busy,
			error: r.error, grid: r.grid })) }));
	for (let c in clients) if (c.ws) queue(c, s);
}

function watched() { return length(filter(clients, (c) => c.ws)) > 0; }

// Makes the radio do what the settings say
function apply(r) {
	if (!r.usable) return;
	let steps = watched() && r.cfg.on ? plan(r) : null;
	r.grid = r.error = null;
	if (length(steps)) {
		r.error = execute({ phy: r.info.name, steps, follow: !!r.busy && !r.cfg.takeover,
			takeover: r.cfg.takeover, dwell: r.cfg.dwell, period: r.cfg.period });
		r.grid = grid(steps);
	} else {
		execute({ phy: r.info.name, stop: true });
		if (steps)
			r.error = `${r.busy.dev} uses this radio but is not on a channel. Take over the radio to sample.`;
	}
	r.steps = steps;
}

function close(c) {
	c.handle.delete();
	c.sock.close();
	c.out = [];
	clients = filter(clients, (o) => o != c);
	// do not stop and start the radios when the page is reloaded
	if (c.ws && !watched()) stop_at = time() + 3;
}

function on_text(text) {
	let r;
	try {
		let c = json(text);
		r = filter(radios, (r) => r.info.name == c.phy)[0];
		if (!r?.usable) return;
		configure(r, c);
		apply(r);
	} catch (e) {
		if (r) r.error = e.message;
	}
	publish();
}

function on_frames(c) {
	while (length(c.data) >= 2) {
		let op = ord(c.data) & 15, n = ord(c.data, 1) & 127, at = 2, text = '';
		if (n == 126) { n = (ord(c.data, 2) << 8) | ord(c.data, 3); at = 4; }
		if (op == CLOSE || n > 4096 || !(ord(c.data, 1) & 128)) return close(c);
		if (length(c.data) < at + 4 + n) return;
		for (let i = 0; i < n; i++)
			text += chr(ord(c.data, at + 4 + i) ^ ord(c.data, at + i % 4));
		c.data = substr(c.data, at + 4 + n);
		if (op == PING) queue(c, frame(PONG, text));
		if (op == TEXT) on_text(text);
	}
}

// Other web pages must not control the radios, not even with a DNS name that points to us
function trusted(host, origin) {
	let name = trim(fs.readfile('/proc/sys/kernel/hostname') ?? '');
	let m = match(host ?? '', /^([^:]+)(:[0-9]+)?$/);
	return m && origin == `http://${host}` && (match(m[1], /^[0-9.]+$/) ||
		lc(m[1]) in [ 'localhost', lc(name), lc(name) + '.lan' ]);
}

function on_request(c) {
	let end = index(c.data, '\r\n\r\n'), head = {};
	if (end < 0) return length(c.data) > 8192 ? close(c) : null;
	let lines = split(substr(c.data, 0, end), '\r\n'), path = split(lines[0], ' ')[1];
	c.data = substr(c.data, end + 4);
	for (let l in lines) {
		let m = match(l, /^([^: ]+): *(.*)$/);
		if (m) head[lc(m[1])] = m[2];
	}
	let key = head['sec-websocket-key'], file = FILES[path];
	if (path == '/ws' && key && trusted(head.host, head.origin)) {
		c.ws = true;
		stop_at = null;
		queue(c, 'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n' +
			`Sec-WebSocket-Accept: ${b64enc(hexdec(sha1(key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11')))}\r\n\r\n`);
		for (let r in radios) if (!r.steps) apply(r);
		publish();
		return on_frames(c);
	}
	let body = file ? fs.readfile(`${sourcepath(0, true)}/static/${file[0]}`) : 'not found\n';
	queue(c, `HTTP/1.1 ${file ? '200 OK' : path == '/ws' ? '403 Forbidden' : '404 Not Found'}\r\n` +
		`Content-Type: ${file ? file[1] : 'text/plain'}; charset=utf-8\r\nContent-Length: ${length(body)}\r\n` +
		'Cache-Control: no-store\r\nConnection: close\r\n\r\n' + body);
	c.done = true;
}

function on_connect(server) {
	let sock = server.accept(null, socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC);
	if (!sock) return;
	if (length(clients) >= 32) return sock.close();
	// a short queue, so that a slow link loses samples instead of falling behind
	sock.setopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144);
	sock.setopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1);
	let c = { sock, data: '', out: [], heard_at: time(), sent_at: time() };
	c.handle = uloop.handle(sock, () => {
		let d = sock.recv(4096, socket.MSG_DONTWAIT);
		if (!length(d)) return close(c);
		c.heard_at = time();
		c.data += d;
		c.ws ? on_frames(c) : c.done ? null : on_request(c);
	}, uloop.ULOOP_READ);
	push(clients, c);
}

function every_second() {
	let t = time();
	for (let c in clients) {
		if (c.ws && t % 5 == 0 && !length(c.out)) queue(c, frame(PING, ''));
		if (t - c.heard_at > 20 || length(c.out) && t - c.sent_at > 10) close(c);
	}
	if (stop_at && t >= stop_at) {
		stop_at = null;
		for (let r in radios) apply(r);
	}
}

return {
	start: function(address, port, run) {
		execute = run;
		let server = socket.listen(address, port, null, 16, true);
		if (!server) die(`cannot listen on ${address}:${port}: ${socket.error()}`);
		uloop.handle(server, () => on_connect(server), uloop.ULOOP_READ);
		uloop.interval(1000, every_second);
		warn(`Open http://${address}:${port}/\n`);
	},

	// often, sends what did not fit into the socket before
	tick: function() {
		for (let c in clients) {
			if (length(c.out)) flush(c);
			if (c.done && !length(c.out)) close(c);
		}
	},

	message: function(m) {
		if (m.phys) {
			let taken = [];
			model = m.model;
			radios = map(m.phys, (info) => {
				let r = { info, usable: info.spectral && info.driver == 'mt76' && length(info.freqs) > 0 };
				let free = filter([ 5180, 2412, 5500, ...info.freqs ], (f) => f in info.freqs && !(f in taken));
				push(taken, free[0]);
				r.cfg = { on: true, tune: `${free[0] ?? info.freqs[0]}:HT20`, period: 20, dwell: 60, takeover: false };
				if (info.driver != 'mt76') r.error = 'Use spectrum.py on your computer for this radio.';
				return r;
			});
			if (!length(filter(radios, (r) => r.info.spectral)))
				error = 'There is no radio with spectral scan support (needs CONFIG_MT7915_SPECTRAL on MT7981)';
		} else if (m.busy) {
			for (let r in radios) {
				r.busy = m.busy[r.info.name];
				if (r.steps && sprintf('%J', plan(r)) != sprintf('%J', r.steps)) apply(r);
			}
		} else if (m.error) {
			for (let r in radios) if (r.info.name == m.phy) r.error = m.error;
		} else {
			return;
		}
		publish();
	},

	// one record of a radio, dropped when the last one is still being sent
	data: function(radio, record) {
		let f = frame(BINARY, chr(2, 0, radio, 0) + record);
		for (let c in clients) if (c.ws && !length(c.out)) queue(c, f);
	}
};

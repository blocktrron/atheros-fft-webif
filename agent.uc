// Runs on the AP, fed over SSH. stdout: TLVs, either JSON (type 0xf0) or a chunk of one
// radio's raw ath9k/ath10k/mt76 sample stream (type 0xf1, prefixed with the radio's index in the
// "phys" message). stdin: one JSON command per line, each for one radio; EOF = quit.
// The next command must not be sent before the previous one is acknowledged.
// With an address and a port as arguments it serves the page itself instead, see server.uc.
import * as fs from 'fs';
import * as uloop from 'uloop';

const DBG = '/sys/kernel/debug/ieee80211';
const web = ARGV[0] ? loadfile(`${sourcepath(0, true)}/server.uc`)() : null;
let names = [];       // all radios, in the order of the "phys" message
let active = {};      // phy -> settings and progress of a radio that is sampling
let downed = {};      // phy -> the user's interfaces we took down
let beat_at = 0, busy_at = 0, timer;
let busy_last = '';

function now() { let c = clock(true); return c[0] * 1000 + c[1] / 1000000; }

function out(data) {
	if (fs.stdout.write(data) == null || !fs.stdout.flush())
		uloop.end();
}

function tlv(type, s) { out(chr(type, length(s) >> 8, length(s) & 255) + s); }

function msg(o) { web ? web.message(o) : tlv(0xf0, sprintf('%J', o)); }

function run(cmd) {
	let p = fs.popen(cmd + ' 2>&1', 'r'), o = trim(p.read('all') ?? '');
	return p.close() == 0 ? null : (o || 'failed') + ` (${cmd})`;
}

function driver(phy) {
	return filter(['ath9k', 'ath10k', 'mt76'], (d) => fs.access(`${DBG}/${phy}/${d}`))[0];
}

function dbg(phy, file) { return `${DBG}/${phy}/${driver(phy)}/${file}`; }

function put(phy, file, val) {
	return fs.writefile(dbg(phy, file), `${val}`) == null
		? `cannot write ${file}: ${fs.error()}` : null;
}

// AR93xx: the FFT engine stays silent on 5 GHz HT40 while the PHY's "dynamic CCK
// disable" bit is set, which ath9k does on every 5 GHz channel. It has to be
// cleared before sampling starts; any channel change sets it again.
const AR_PHY_MODE = '0xa208', DYN_CCK_DISABLE = 0x100;

function cck_disable(phy, on) {
	let err = put(phy, 'regidx', AR_PHY_MODE);
	if (err) return err;
	let v = int(trim(fs.readfile(dbg(phy, 'regval')) ?? ''), 16);
	if (type(v) != 'int') return 'cannot read the PHY mode register';
	return put(phy, 'regval', sprintf('0x%x', on ? v | DYN_CCK_DISABLE : v & ~DYN_CCK_DISABLE));
}

// Older ath9k chips have a different register at that address
function is_ar93xx(phy) {
	let dev = `/sys/class/ieee80211/${phy}/device`;
	let id = fs.readfile(`${dev}/device`);
	if (id) return int(trim(id), 16) >= 0x30;
	return index(fs.readfile(`${dev}/of_node/compatible`) ?? 'ar9130', 'ar9130') < 0;
}

function needs_cck(r) {
	let s = r.steps[r.step];
	return r.ar93xx && s[0] > 5000 && s[1] != 'HT20';
}

// One bin is 343.75 kHz in all three cases
const ATH10K_BINS = { HT20: 64, 'HT40+': 128, 'HT40-': 128, '80MHz': 256 };

// MT7981 records raw I/Q samples at this point of the receive path, at twice the channel width
const MT76_TAP = '0x104';
const MT76_RECORD = 32796;

function drain(phy, discard) {
	let f = fs.open(dbg(phy, 'spectral_scan0'), 'r'), d, got = false;
	let id = index(names, phy);
	if (!f) return got;
	for (let i = 0; i < 32 && length(d = f.read(web ? MT76_RECORD : 32768)); i++) {
		got = true;
		if (!discard) web ? web.data(id, d) : tlv(0xf1, chr(id) + d);
	}
	f.close();
	return got;
}

// The user's own interfaces on a phy, those that are up or all
function vifs(phy, all) {
	return filter(fs.lsdir('/sys/class/net') ?? [], (d) => index(d, 'fft-') != 0 &&
		trim(fs.readfile(`/sys/class/net/${d}/phy80211/name`) ?? '') == phy &&
		(all || +trim(fs.readfile(`/sys/class/net/${d}/flags`) ?? '0') & 1));
}

// Reports radios whose channel is pinned by an interface in use. One without a channel, like
// a client that is not connected, also keeps us from tuning.
function report_busy() {
	let busy = {};
	for (let phy in fs.lsdir(DBG) ?? [])
		for (let dev in vifs(phy)) {
			let p = fs.popen(`iw dev ${dev} info`, 'r');
			let m = match(p.read('all') ?? '', /channel [0-9]+ \(([0-9]+) MHz\), width: ([0-9]+) MHz[^,]*, center1: ([0-9]+)/);
			p.close();
			if (m) busy[phy] = { dev, freq: +m[1], width: +m[2], center: +m[3] };
			else busy[phy] ??= { dev };
		}
	let s = sprintf('%J', busy);
	if (s != busy_last) msg({ busy });
	// the driver was loaded again, start over
	if (web && join(' ', names) != join(' ', sort(filter(fs.lsdir(DBG) ?? [], driver)))) uloop.end();
	busy_last = s;
}

function restore(phy) {
	for (let d in downed[phy] ?? []) run(`ip link set ${d} up`);
	delete downed[phy];
}

function trigger(r) {
	let err = put(r.phy, 'spectral_scan_ctl', 'trigger');
	return r.mt76 && index(err ?? '', 'busy') >= 0
		? 'the driver refuses to sample now, as it does while the channel needs radar detection' : err;
}

function tune(r) {
	let s = r.steps[r.step];
	// mac80211 goes to its default channel first, do not sample that
	if (r.mt76 && !r.follow) put(r.phy, 'spectral_scan_ctl', 'disable');
	return (r.follow ? null : run(`iw dev fft-${r.phy} set freq ${s[0]} ${s[1]}`)) ??
		(needs_cck(r) ? cck_disable(r.phy, false) : null) ??
		(r.ath10k ? put(r.phy, 'spectral_bins', ATH10K_BINS[s[1]]) : null) ??
		put(r.phy, 'spectral_scan_ctl', 'background') ??
		trigger(r);
}

function stop(phy) {
	let r = active[phy];
	if (!r) return;
	put(phy, 'spectral_scan_ctl', 'disable');
	if (needs_cck(r)) cck_disable(phy, true);
	if (!r.follow) run(`iw dev fft-${phy} del`);
	delete active[phy];
}

function start(c) {
	if (!fs.access(dbg(c.phy, 'spectral_scan_ctl')))
		return `${c.phy}: driver has no spectral scan support`;
	let dev = `fft-${c.phy}`;
	if (fs.access(`/sys/class/net/${dev}`)) run(`iw dev ${dev} del`);
	active[c.phy] = c;
	c.step = 0;
	c.ath10k = driver(c.phy) == 'ath10k';
	c.mt76 = driver(c.phy) == 'mt76';
	c.ar93xx = !c.ath10k && !c.mt76 && is_ar93xx(c.phy);
	if (c.takeover)
		for (let d in vifs(c.phy)) {
			push(downed[c.phy] ??= [], d);
			run(`ip link set ${d} down`);
		}
	let err = (c.follow ? null :
			run(`iw phy ${c.phy} interface add ${dev} type monitor flags none`) ??
			run(`ip link set ${dev} up`)) ??
		(c.ath10k ? null : c.mt76 ?
			put(c.phy, 'spectral_tap', MT76_TAP) ??
			put(c.phy, 'spectral_antenna', 0) ??
			put(c.phy, 'spectral_count', 1) ??
			put(c.phy, 'spectral_period', c.period) :
			put(c.phy, 'spectral_short_repeat', c.short_repeat) ??
			put(c.phy, 'spectral_period', c.period) ??
			put(c.phy, 'spectral_fft_period', c.fft_period));
	if (!err) { drain(c.phy, true); err = tune(c); }
	if (err) stop(c.phy);
	c.data_at = now();
	c.hop_at = c.data_at + c.dwell;
	return err;
}

function info() {
	let phys = [];
	for (let phy in sort(fs.lsdir(DBG) ?? [])) {
		if (!driver(phy)) continue;
		let p = fs.popen(`iw phy ${phy} info`, 'r'), freqs = [];
		let caps = p.read('all') ?? '';
		for (let m in match(caps, /\* ([0-9]+)(\.[0-9]+)? MHz \[[0-9]+\] \(([^)]*)\)/g))
			if (m[3] != 'disabled') push(freqs, +m[1]);
		p.close();
		push(names, phy);
		push(phys, { name: phy, driver: driver(phy), freqs, vht: index(caps, 'VHT Capabilities') >= 0,
			bw160: !!match(caps, /HE160\/|Supported Channel Width: 160 MHz/),
			spectral: !!fs.access(dbg(phy, 'spectral_scan_ctl')) });
	}
	msg({ phys, model: trim(fs.readfile('/tmp/sysinfo/model') ?? 'unknown') });
}

function execute(c) {
	stop(c.phy);
	if (!c.takeover) restore(c.phy);
	return c.stop ? null : start(c);
}

signal('SIGPIPE', 'ignore');
uloop.init();
info();
// clean up after an agent that was killed
for (let phy in names)
	if (fs.access(`/sys/class/net/fft-${phy}`)) {
		run(`iw dev fft-${phy} del`);
		for (let d in vifs(phy, true)) run(`ip link set ${d} up`);
	}
report_busy();

let input;
if (web)
	web.start(ARGV[0], ARGV[1], execute);
else
	input = uloop.handle(fs.stdin, () => {
		let l = fs.stdin.read('line');
		if (!length(l)) return uloop.end();
		let c = json(l);
		msg({ ack: c.id, error: execute(c) });
	}, uloop.ULOOP_READ);

function service(r) {
	if (drain(r.phy)) r.data_at = now();
	let t = now();
	// a chip reset stops the sampling, so start it again when it stalls
	if (length(r.steps) > 1 ? t < r.hop_at : t - r.data_at <= (r.ath10k ? 500 : 2000))
		return;
	r.data_at = t;
	r.step = (r.step + 1) % length(r.steps);
	let err = tune(r);
	if (err) { stop(r.phy); msg({ phy: r.phy, error: err }); }
	r.hop_at = now() + r.dwell;
}

const TICK = web ? 10 : 40;
timer = uloop.timer(TICK, () => {
	for (let r in values(active)) service(r);
	web?.tick();
	let t = now();
	if (t >= beat_at) { msg({ beat: true }); beat_at = t + 1000; }
	if (t >= busy_at) { report_busy(); busy_at = now() + 3000; }
	timer.set(TICK);
});

let failure;
try { uloop.run(); } catch (e) { failure = e; }
for (let phy in names) {
	stop(phy);
	restore(phy);
}
if (failure) die(failure);

// Runs on the AP, fed over SSH. stdout: raw ath9k/ath10k FFT TLVs, interleaved with
// our own TLVs (type 0xf0, JSON). stdin: one JSON command per line; EOF = quit.
import * as fs from 'fs';
import * as uloop from 'uloop';

const DBG = '/sys/kernel/debug/ieee80211';
let cur = null, step = 0, hop_at = 0, beat_at = 0, busy_at = 0, data_at = 0, timer;
let downed = [];      // the user's interfaces we took down
let busy_last = '';

function now() { let c = clock(true); return c[0] * 1000 + c[1] / 1000000; }

function out(data) {
	if (fs.stdout.write(data) == null || !fs.stdout.flush())
		uloop.end();
}

function msg(o) {
	let s = sprintf('%J', o);
	out(chr(0xf0, length(s) >> 8, length(s) & 255) + s);
}

function run(cmd) {
	let p = fs.popen(cmd + ' 2>&1', 'r'), o = trim(p.read('all') ?? '');
	return p.close() == 0 ? null : (o || 'failed') + ` (${cmd})`;
}

function driver(phy) {
	return filter(['ath9k', 'ath10k'], (d) => fs.access(`${DBG}/${phy}/${d}`))[0];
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

function needs_cck(s) { return cur.ar93xx && s[0] > 5000 && s[1] != 'HT20'; }

// One bin is 343.75 kHz in all three cases
const ATH10K_BINS = { HT20: 64, 'HT40+': 128, 'HT40-': 128, '80MHz': 256 };

function drain(phy, discard) {
	let f = fs.open(dbg(phy, 'spectral_scan0'), 'r'), d, got = false;
	if (!f) return got;
	for (let i = 0; i < 32 && length(d = f.read(32768)); i++) {
		got = true;
		if (!discard) out(d);
	}
	f.close();
	return got;
}

// The user's own interfaces that are up on a phy
function vifs(phy) {
	return filter(fs.lsdir('/sys/class/net') ?? [], (d) => index(d, 'fft-') != 0 &&
		trim(fs.readfile(`/sys/class/net/${d}/phy80211/name`) ?? '') == phy &&
		(+trim(fs.readfile(`/sys/class/net/${d}/flags`) ?? '0') & 1));
}

// Reports radios whose channel is pinned by an interface in use
function report_busy() {
	let busy = {};
	for (let phy in fs.lsdir(DBG) ?? [])
		for (let dev in vifs(phy)) {
			let p = fs.popen(`iw dev ${dev} info`, 'r');
			let m = match(p.read('all') ?? '', /channel [0-9]+ \(([0-9]+) MHz\), width: ([0-9]+) MHz[^,]*, center1: ([0-9]+)/);
			p.close();
			if (m) busy[phy] = { dev, freq: +m[1], width: +m[2], center: +m[3] };
		}
	let s = sprintf('%J', busy);
	if (s != busy_last) msg({ busy });
	busy_last = s;
}

function restore() {
	for (let d in downed) run(`ip link set ${d} up`);
	downed = [];
}

function tune() {
	let s = cur.steps[step];
	return (cur.follow ? null : run(`iw dev fft-${cur.phy} set freq ${s[0]} ${s[1]}`)) ??
		(needs_cck(s) ? cck_disable(cur.phy, false) : null) ??
		(cur.ath10k ? put(cur.phy, 'spectral_bins', ATH10K_BINS[s[1]]) : null) ??
		put(cur.phy, 'spectral_scan_ctl', 'background') ??
		put(cur.phy, 'spectral_scan_ctl', 'trigger');
}

function stop() {
	if (!cur) return;
	put(cur.phy, 'spectral_scan_ctl', 'disable');
	if (needs_cck(cur.steps[step])) cck_disable(cur.phy, true);
	if (!cur.follow) run(`iw dev fft-${cur.phy} del`);
	cur = null;
}

function start(c) {
	if (!fs.access(dbg(c.phy, 'spectral_scan_ctl')))
		return `${c.phy}: driver has no spectral scan support`;
	let dev = `fft-${c.phy}`;
	if (fs.access(`/sys/class/net/${dev}`)) run(`iw dev ${dev} del`);
	cur = c; step = 0;
	c.ath10k = driver(c.phy) == 'ath10k';
	c.ar93xx = !c.ath10k && is_ar93xx(c.phy);
	if (c.takeover)
		for (let d in vifs(c.phy)) {
			push(downed, d);
			run(`ip link set ${d} down`);
		}
	let err = (c.follow ? null :
			run(`iw phy ${c.phy} interface add ${dev} type monitor flags none`) ??
			run(`ip link set ${dev} up`)) ??
		(c.ath10k ? null :
			put(c.phy, 'spectral_short_repeat', c.short_repeat) ??
			put(c.phy, 'spectral_period', c.period) ??
			put(c.phy, 'spectral_fft_period', c.fft_period));
	if (!err) { drain(c.phy, true); err = tune(); }
	if (err) stop();
	data_at = now();
	hop_at = data_at + c.dwell;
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
		push(phys, { name: phy, driver: driver(phy), freqs, vht: index(caps, 'VHT Capabilities') >= 0,
			spectral: !!fs.access(dbg(phy, 'spectral_scan_ctl')) });
	}
	msg({ phys, model: trim(fs.readfile('/tmp/sysinfo/model') ?? 'unknown') });
}

signal('SIGPIPE', 'ignore');
uloop.init();
report_busy();
info();

let last_phy;
let input = uloop.handle(fs.stdin, () => {
	let l = fs.stdin.read('line');
	if (!length(l)) return uloop.end();
	let c = json(l);
	stop();
	if (!c.takeover || c.phy != last_phy) restore();
	last_phy = c.phy;
	msg({ ack: c.id, error: c.stop ? null : start(c) });
}, uloop.ULOOP_READ);

timer = uloop.timer(40, () => {
	let t = now();
	if (cur) {
		if (drain(cur.phy)) data_at = t;
		// a chip reset stops the sampling, so start it again when it stalls
		if (length(cur.steps) > 1 ? t >= hop_at : t - data_at > (cur.ath10k ? 500 : 2000)) {
			data_at = t;
			step = (step + 1) % length(cur.steps);
			let err = tune();
			if (err) { stop(); msg({ error: err }); }
			hop_at = now() + (cur?.dwell ?? 0);
		}
	}
	if (t >= beat_at) { msg({ beat: true }); beat_at = t + 1000; }
	if (t >= busy_at) { report_busy(); busy_at = now() + 3000; }
	timer.set(40);
});

uloop.run();
stop();
restore();

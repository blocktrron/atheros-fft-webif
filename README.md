# ath9k/ath10k/MT7981 spectrum viewer

Live spectrum and waterfall in the browser, fed by the radios of a remote OpenWrt AP: the ath9k or ath10k FFT
(spectral scan), or raw samples from the Wi-Fi 6 radios of the MediaTek MT7981 (mt7915e driver).
All radios of the AP are detected and shown side by side, each with its own channel and sampling settings.
The web server runs on your computer and only listens on 127.0.0.1. With MT7981 it can also run on the AP itself.

    ./spectrum.py -J root@JUMPHOST root@AP     # then open http://127.0.0.1:8073/
    ./spectrum.py --demo                       # simulated signals, no AP needed

Local: python3 with numpy and websockets, plus key-based SSH to the AP.
SSH host keys of the AP and jump host are not verified (see `ssh_config`), so only use this on networks you trust.
AP: `ucode` with the fs and uloop modules, `iw`, and an image built with these options:

- ath9k, ath10k: `CONFIG_PACKAGE_ATH_DEBUG=y` and `CONFIG_PACKAGE_ATH_SPECTRAL=y`
- MT7981: the mt76 patch "wifi: mt76: mt7915: add spectral capture support for MT7981" and `CONFIG_KERNEL_DEBUG_FS=y`

## On the AP itself (MT7981 only)

    ucode agent.uc 192.168.1.1 8073            # then open http://192.168.1.1:8073/

This needs no Python, only `agent.uc`, `server.uc` and `static/` in one directory on the AP, and in addition the digest and
socket modules of `ucode`. The page has no password: everyone who can reach the address can switch the radios off the air.
If you take over a radio, use a wired connection, or you lose the page together with the Wi-Fi.

## How it works and what to expect

- `agent.uc` is copied to `/tmp` on the AP and controls the radio. It stops sampling when no browser is open.
- All radios sample at the same time and share the AP's CPU and the SSH link. If samples get lost, raise the sample period
  or switch a radio off.
- If an interface is using a radio, the viewer watches that interface's channel. "Take over radio" brings the
  interface down so you can pick any channel or sweep a band, and brings it back up afterwards.
- ath10k: up to 80 MHz per tuning, with the bin count set to match (343.75 kHz per bin). The sample period cannot be set.
- On 5 GHz HT40 the AR93xx FFT engine is silent while ath9k's "dynamic CCK disable" bit (0x100 in PHY register 0xa208) is set.
  The agent clears it while sampling and sets it again afterwards.
- MT7981: up to 160 MHz per tuning, 312.5 kHz per bin. The radio delivers raw I/Q samples and the browser does the FFT
  (`static/iq.js`). Every capture is a snapshot of 26 to 205 µs, depending on the channel width, and takes 64 KiB on the
  network: 13 Mbit/s per radio over SSH at the default sample period of 40 ms, 18 Mbit/s on the AP itself at 20 ms.
  The period is in ms here, 10 is the shortest.
- MT7981: a channel change takes about 250 ms, so a sweep over 5 GHz takes about 2 s.
- MT7981: the driver refuses to sample while an AP runs on a channel that needs radar detection (DFS).
  Taking over the radio works there.
- MT7981: the driver does not report the receive gain. Levels use a fixed offset per band that puts the noise of a quiet
  channel at -113 dBm per bin, so they are rough estimates.
- ath9k, ath10k: levels are estimated from RSSI and noise floor spread over the FFT bins (312.5 kHz each on ath9k);
  they are not calibrated.

Tests: `python3 test_spectrum.py`, those for the FFT need `node`

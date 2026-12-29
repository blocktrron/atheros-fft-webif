# ath9k/ath10k spectrum viewer

Live spectrum and waterfall in the browser, fed by the ath9k or ath10k FFT (spectral scan) of a remote OpenWrt AP.
All radios of the AP are detected and shown side by side, each with its own channel and sampling settings.
The web server runs locally and only listens on 127.0.0.1.

    ./spectrum.py -J root@JUMPHOST root@AP     # then open http://127.0.0.1:8073/
    ./spectrum.py --demo                       # simulated signals, no AP needed

Local: python3 with numpy and websockets, plus key-based SSH to the AP.
SSH host keys of the AP and jump host are not verified (see `ssh_config`), so only use this on networks you trust.
AP: image built with `CONFIG_PACKAGE_ATH_DEBUG=y` and `CONFIG_PACKAGE_ATH_SPECTRAL=y`; `ucode` with the fs and uloop modules, `iw`.

- `agent.uc` is copied to `/tmp` on the AP and controls the radio. It stops sampling when no browser is open.
- All radios sample at the same time and share the AP's CPU and the SSH link. If samples get lost, raise the sample period
  or switch a radio off.
- If an interface is using a radio, the viewer watches that interface's channel. "Take over radio" brings the
  interface down so you can pick any channel or sweep a band, and brings it back up afterwards.
- ath10k: up to 80 MHz per tuning, with the bin count set to match (343.75 kHz per bin). The sample period cannot be set.
- On 5 GHz HT40 the AR93xx FFT engine is silent while ath9k's "dynamic CCK disable" bit (0x100 in PHY register 0xa208) is set.
  The agent clears it while sampling and sets it again afterwards.
- Levels are estimated from RSSI and noise floor spread over the FFT bins (312.5 kHz each on ath9k); they are not calibrated.

Tests: `python3 test_spectrum.py`

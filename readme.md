# NetBench

Use [lan_test.py](lan_test.py) to compare LAN connections from the same Mac: direct Ethernet, a pair of MoCA adapters (such as the ScreenBeam ECB7250), Wi-Fi, or anything else. Each run measures throughput, latency under load, jitter and packet loss, and is saved under a name you choose. You can then compare any two or more saved runs side by side.

## Setup

- **Client (Mac)** — Python 3.7 or later (3.10 or later for the web interface), `ping`, and `iperf3`. If you use Homebrew, install `iperf3` with `brew install iperf3`. The script uses the Python standard library.
- **Server (Linux)** — A wired machine running `iperf3`. On Debian or Ubuntu, install it with `sudo apt install iperf3`. Start `iperf3 -s` and leave it running for all tests. The default port is 5201 (TCP and UDP).

| Run | Connection from the Mac to the switch |
| --- | --- |
| Ethernet | Mac → Ethernet cable → switch (turn Wi-Fi off) |
| MoCA | Mac → Ethernet → MoCA adapter → coax → MoCA adapter → Ethernet → same switch port (turn Wi-Fi off) |
| Wi-Fi | Mac → Wi-Fi → access point → switch (unplug the Mac's Ethernet cable) |

A short coax cable gives you a baseline for the MoCA adapter pair. Use the wall jacks and coax run you plan to keep to measure the installed setup, and save it under a different name, such as `moca installed`.

### For fair comparisons

- Use the same server, switch port and test duration for every run.
- Test at a similar time of day. Other traffic in the house shares MoCA and Wi-Fi.
- Keep the Mac plugged in to power, not on battery.
- Run Wi-Fi tests 3 times (the menu suggests this) from the spot where you will actually use the connection.
- If the script warns that wired idle ping is over 1 ms, look for energy-efficient Ethernet or power-saving settings on the Mac, server or switch. That delay is added to every result.

## Web interface

```sh
python3 web.py
```

This opens NetBench in your browser at `http://127.0.0.1:8765/`. It has three tabs:

- **Run a test**: the same settings as the menu, plus a **Check connection** button that runs the pre-flight checks. During a run you see a live log, the elapsed time and about how long is left. **Cancel** stops after the step that's running, and nothing is saved.
- **Results**: every saved run. Open one to see its summary, charts and all its numbers, and to rename it, edit its notes or delete it. For multi-pass runs it also charts each pass.
- **Compare**: tick two or more results (up to 8) and pick a baseline. You get the summary table (★ marks the best, with % change from the baseline and good/fair/poor badges) and charts:
  - TCP throughput
  - Latency, with the median as the bar and a whisker up to the 95th percentile
  - UDP jitter
  - UDP packet loss
  - For runs that include the real-life tests: real-life throughput and latency

  Each chart has a **PNG** button. **All numbers** opens the full table. The address bar keeps the comparison (for example `#compare/ethernet,moca`), so you can bookmark it.

The page follows your system's light or dark setting; the button at the top right overrides it. The web interface and the command line share the same `results/` folder and settings.

Only one test runs at a time. Leave the terminal window with `web.py` open while you use the page, and press Ctrl-C there to stop it.

**Use it from another device.** By default only this computer can open the page. To use it from a phone or another computer on your network, start it with `python3 web.py --host 0.0.0.0` and open `http://<this computer's IP>:8765/`. Anyone on the network who can reach that address can start tests and edit results. Other options: `--port` and `--no-browser`.

## Interactive menu

Open Terminal in this folder and run:

```sh
python3 lan_test.py
```

```
LAN tester - 3 saved result(s), server 192.168.1.148, 15 s
 1) Run a new test
 2) List saved results
 3) Compare results
 4) View one result
 5) Rename / edit notes / delete a result
 6) Settings (server, seconds, internet speed)
 0) Quit
```

**Run a new test** asks for:
- A label, which can be any text, such as `ethernet`, `moca`, `wifi` or `wifi upstairs`.
- Optional notes.
- The server address and test duration. These are remembered for next time.
- How many passes to run.
- Your internet plan speed in Mbps, for the real-life tests. Enter 0 to skip them.

Before the long test starts, it checks that:
- The server answers ping and `iperf3 -s` is reachable, so it fails in seconds rather than minutes.
- Traffic goes over the connection you meant to test. For example, a run labelled `wifi` warns you if the Ethernet cable is still carrying the traffic.
- The wired link negotiated 1 Gbps full duplex.

It then shows how long the test will take. Press Ctrl-C during a test to cancel it.

**Compare results** lists the saved runs. Enter numbers such as `1,3`, `1-3` or `all`. **The first one you list is the baseline** that the others are compared against.

**View one result** shows a single run. For multi-pass runs, it also shows each pass so you can see how much the results varied.

## Command line

The same actions are available for scripts:

```sh
python3 lan_test.py run ethernet 192.168.1.148
python3 lan_test.py run "wifi upstairs" 192.168.1.148 --repeat 3 --notes "AP in hallway"
python3 lan_test.py run moca 192.168.1.148 --internet-mbps 1000   # add the real-life tests
python3 lan_test.py list
python3 lan_test.py view wifi-upstairs
python3 lan_test.py compare                         # all saved results
python3 lan_test.py compare ethernet moca wifi-upstairs   # ethernet is the baseline
```

## What each run measures

One pass of stress tests takes about 2½ minutes with the default 15-second duration.

| Test | What it tells you |
| --- | --- |
| Idle ping (50 pings, 10 s) | Base latency when the connection is quiet. |
| TCP up / down, 1 stream | Speed of a single transfer in each direction. Up is Mac → server. |
| TCP up / down, 4 streams, **with ping** | Maximum combined speed, plus latency while the link is busy in that one direction. |
| TCP simultaneous up + down, **with ping** | Speed and latency when both directions are busy. MoCA and Wi-Fi share the medium by taking turns, so this test often shows differences that one-way tests hide. |
| UDP 25 Mbps up / down (10 s each) | Packet loss and jitter at a steady rate similar to a 4K stream or a video call. TCP resends lost data, so its speed numbers hide loss; this test shows it. |

These are stress tests: each one sends as much data as the link can carry. They show the link's limit, not what everyday use feels like.

### Real-life tests

Real-life tests run only when you give an internet plan speed: from the menu, or with `--internet-mbps` on the command line (the command line skips them by default). They add about 1½ minutes per pass. All internet traffic in the home passes through the gateway, so it can't go faster than the plan. These tests cap traffic at that speed to show what the room will actually get.

| Test | What it tells you |
| --- | --- |
| Download at plan speed (4 streams), **with ping** | A computer downloading at full internet speed. Shows whether the link keeps up and how much latency it adds. |
| Upload + download at plan speed (2 streams each way), **with ping** | A big download plus an upload, such as cloud backup or a video call, both at the plan speed (assumes a symmetric fiber plan). |
| 4K stream: UDP 40 Mbps down for 30 s | A high-bitrate Apple TV 4K stream. Any loss here means stutter or lower picture quality. |

The summary adds two rows for these tests: **Added latency, real-life** and **4K stream packet loss**. They use the same good/fair/poor grades as the matching stress-test rows.

Latency during load is sampled 5 times a second, so each phase has about 65 samples.

Each saved result also records:
- The interface used.
- The wired link speed or, for Wi-Fi, the signal and noise, channel/band, and link rate.
- Your notes.

With several passes, the saved numbers are the median of the passes.

## Read the comparison

The comparison starts with a **Summary**. For each metric, `*` marks the best connection, and non-baseline columns show the change versus the baseline in percent.

| Summary row | Meaning | Good / fair / poor |
| --- | --- | --- |
| Slowest TCP test | The lowest speed across all six TCP tests: what you can count on. | Higher is better |
| Worst latency under load | The highest 95th-percentile ping during the download, upload or simultaneous tests. | Lower is better |
| Added latency under load | How much that rises above idle latency. A large rise ("bufferbloat") causes lag in calls and games while something else is downloading. | under 5 ms / under 30 ms / more |
| Jitter under load | The average change in latency from one ping to the next. High jitter causes choppy calls. | under 2 ms / under 10 ms / more |
| UDP packet loss | The share of steady-rate packets that never arrived. | under 0.1% / under 1% / more |

The detailed sections follow:

- **Connection** — date, interface, wired link speed or Wi-Fi signal/noise, channel and link rate, and number of passes. For Wi-Fi, a signal of −60 dBm or stronger (closer to 0) is good, and −70 dBm or weaker is marginal.
- **TCP throughput** — `Mbps / retransmits`. For example, `940.2 / 72` means the receiver measured 940.2 Mbps and the sender re-sent 72 packets. Wi-Fi retries lost packets at the radio level, so low retransmit counts do not prove a Wi-Fi link is clean; check the UDP loss.
- **Latency** — `median / 95th percentile / jitter / loss %` in each phase. The 95th percentile means 95% of pings were at or below this value. It reflects spikes better than the average.
- **UDP** — `loss % / jitter ms` in each direction.

**The gigabit limit:** if the Mac, switch or server is connected at 1 Gbps, every good wired link tops out around 940 Mbps in one-way tests. In that case the comparison points out that those rows can't tell the links apart. Use the simultaneous, latency and UDP rows instead. To measure beyond gigabit on the ECB7250, you need at least 2.5 GbE on every part of the path.

If the compared runs used different servers or durations, the comparison starts with a warning.

## Saved results

Runs are saved in the `results/` folder next to the script, one JSON file per label (`results/wifi-upstairs.json` for the label `wifi upstairs`). Running a label again replaces its previous result; the menu asks first. `results/settings.json` holds the default server, duration and internet plan speed.

Results saved by older versions of the script still load. They show `n/a` for measurements that didn't exist yet, and their latency appears as `avg, max, loss`. Run those tests again to get the full set.

If a test reports a connection error, make sure `iperf3 -s` is still running on the Linux box and that the Mac can reach its wired IP on port 5201.

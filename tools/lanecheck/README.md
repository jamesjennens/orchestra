# The lane check

`lane_check.py` compares the lanes a register names with the tmux sessions that are there. It only reads.

## Limits

- **The 10 s limit of a call can be exceeded.** The check starts `sudo` or `tmux` by a fork of itself. If the kernel holds up that fork, it holds up the whole Python interpreter, and with it the clock that would end the call.
- **A call the check gave up on can outlive the check,** even one whose start was not finished. `sudo` may run as root by then, so the check can neither end it nor wait for it. The next pass finds it in `/proc` and reports that user as `call-outstanding`.

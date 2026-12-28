# The chip as a USB mouse: bench instructions

**Untested.** No computer has seen this device yet. The firmware (`toolchain/emu/usb_device.py`) has only met a
simulated host.

## Parts

- The Basys 3 with its own USB cable. That cable powers it and carries the commands.
- A USB-A plug with four open wires, or a USB-A male breakout board.
- One 1.3 kΩ resistor, 1 %, and jumper wires.
- A multimeter.
- A cheap powered USB hub, to go between the plug and the computer.

The computer that sees the mouse can be the one that runs the script.

## Wiring

| USB wire (usual colour) | Goes to |
|---|---|
| D+ (green) | JB pin 1 |
| D- (white) | JB pin 2, and one end of the 1.3 kΩ resistor |
| GND (black) | JB pin 5 |
| 5 V (red) | nothing: tape its end |
| the resistor's other end | JB pin 3 |

USB asks for 1.5 kΩ ±5 % from D- to 3.3 V. The board's own 200 Ω in pin 3 makes up the rest.

Colours differ between cables. Find the 5 V wire with the multimeter before you connect any of them.

## The bitstream

Add this line at the end of `fpga/basys3.xdc`, build as in `fpga/README.md`, and don't commit it:

```tcl
set_property PULLUP false [get_ports {JB[0] JB[1] JB[2]}]
```

With the pull-ups on, D+ sits near mid-level and the computer never sees an unplug. The other bring-up layers
need them, so keep both bitstreams.

## Steps

1. With the USB plug out of the computer, wire up and check the table again.
2. Program the new bitstream, all switches down. Run `python host/bringup.py --port COM5 id`: ID 0x5E.
3. On Linux, start `sudo dmesg -w` in another window. On Windows, open Device Manager.
4. Put the USB plug in the hub, and the hub in the computer. Nothing should happen yet: the resistor has no voltage.
5. Run `python host/usb_device.py --port COM5`. The computer should find a low-speed device 1209:0001, a mouse,
   and the pointer should draw squares.
6. Press Ctrl-C. The computer should report an unplug. Then take the plug out.

If step 5 fails, keep the `dmesg` lines. "device descriptor read/64, error -71" means that the computer saw the
device and got a bad answer or none. No line at all points to the resistor, to pin 3 or to the bitstream. The
script stops with "the computer isn't polling the mouse" when no report was fetched for 10 s.

## Don't

- Never let the 5 V wire touch a JB pin. The pins take 3.3 V.
- Connect nothing to JB pin 6 or 12. They are the board's 3.3 V supply.
- Don't plug into the computer before the new bitstream is loaded.
- Don't leave it running with the computer off. The resistor would feed a computer that has no power.
- Add no series resistors. The board has 200 Ω in each JB line.
- Leave JB pin 4 open.

# The chip as a USB mouse: bench instructions

**Untested.** No computer has seen this device yet. The firmware (`toolchain/emu/usb_device.py`) has only met a
simulated host.

## Parts

- The Basys 3 with its own USB cable. That cable powers it and carries the commands.
- A USB-A plug with four open wires, or a USB-A male breakout board.
- One 1.3 kΩ resistor, 1 %, and jumper wires.
- A multimeter.
- A cheap powered USB hub, to go between the plug and the computer.

The computer that sees the mouse can be the one that runs the script. Try Linux first: `dmesg` says what failed.

## The bitstream

Add this line at the end of `fpga/basys3.xdc`, build as in `fpga/README.md`, and don't commit it:

```tcl
set_property PULLUP false [get_ports {JB[0] JB[1] JB[2]}]
```

Build from a commit with the CODEC on (#232 or later). WNS and WHS must both be 0 or more. With the pull-ups on,
D+ sits near mid-level and the computer never sees an unplug. The other bring-up layers need them, so keep both
bitstreams.

## Find the wires

Colours differ between cables, so measure. Keep the plug out of everything. In the meter's continuity mode, go from
the plug's contacts to the wires:

| Plug contact | USB wire (usual colour) | Goes to |
|---|---|---|
| 1 | 5 V (red) | nothing: tape its end now |
| 2 | D- (white) | JB pin 2, and one end of the 1.3 kΩ resistor |
| 3 | D+ (green) | JB pin 1 |
| 4 | GND (black) | JB pin 5 |
| | the resistor's other end | JB pin 3 |

USB asks for 1.5 kΩ ±5 % from D- to 3.3 V. The board's own 200 Ω in pin 3 makes up the rest.

JB pin 5 (ground) sits next to pin 6 (3.3 V). Before you wire, check that pin 5 has continuity to the board's
ground with the board off, and that pin 6 reads 3.3 V with it on.

## Steps

1. Switch the board off, keep the USB plug out, wire up, and check the table again.
2. Switch it on and program the new bitstream, all switches down. JB pins 1, 2 and 3 must not read 3.3 V. If they
   do, this is the old bitstream.
3. Run `python host/bringup.py --port COM5 id`: ID 0x5E.
4. Run `python host/usb_device.py --port COM5` with the plug still out. D- (JB pin 2) should read about 3.3 V, and
   near 0 V again after Ctrl-C.
5. On Linux, start `sudo dmesg -w` in another window. On Windows, open Device Manager.
6. Put the plug in the hub, and the hub in the computer. Nothing should happen yet: the resistor has no voltage.
7. Run the script again. The computer should find a low-speed device 1209:0001, a mouse, and the pointer should
   draw squares.
8. Press Ctrl-C. The computer should report an unplug. Then take the plug out.

**To stop at once,** press btnC. It resets the chip, which lets go of the lines. Then take the plug out.

## If it fails

| You see | It means |
|---|---|
| "device descriptor read/64, error -71" | the computer saw the device and got a bad answer or none. Keep the `dmesg` lines |
| a new full-speed device | D+ and D- are swapped, or the old bitstream is loaded |
| no line at all | the resistor, pin 3 or the bitstream |
| the script stops with "the computer isn't polling the mouse" | no report was fetched for 60 s. If `dmesg` shows the mouse, it did enumerate, but nothing has opened it |
| led[2] (ERR) is on | normal: the firmware's check for new reports sets it |

## Don't

- Never let the 5 V wire touch a JB pin. The pins take 3.3 V.
- Connect nothing to JB pin 6 or 12. They are the board's 3.3 V supply.
- Don't plug into the computer before the new bitstream is loaded. If the board loses power or you program it again,
  take the plug out first.
- Don't leave it running with the computer off. The resistor would feed a computer that has no power.
- Add no series resistors. The board has 200 Ω in each JB line.
- Leave JB pin 4 open.

# Draw record (OPERATOR.md step 2), 2026-12-30

- Pool hash rechecked at 12:00 UTC from the trial-rtl checkout: 611b1f762298cbd88698ff49739cae95bbe4d7412c31619a3d5c2d9ce9b6513d (as published, #253)
- drand quicknet round 35276212, fetched 12:00:32 UTC: `round_35276212.json`
- randomness c7c8411b97eedfe50993f1e01c83710f7bf6dd2d960e2913c246ecc77b4d5d37 (= SHA-256 of the signature, checked)
- `python -m emu.trial draw pool/variants <randomness> 2`: nec_ir_fast_repeat, onewire_dibit_slots
- `python -m emu.trial draw pool/new <randomness> 6`: real_b_adb_talk, inv_toggle_width_crc, inv_od_query_bus, real_a_zacwire_tsic306, inv_nibble_handshake, real_b_cbm_iec_serial

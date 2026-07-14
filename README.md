# CounterPicker Companion

The optional local companion for **[LoL Counter Picker](https://lolcounterpicker.com)** — a free
League of Legends draft-helper website.

This tiny program lets the website auto-detect your champ select and live game, so enemy picks,
bans and your lane fill in by themselves. **It is completely optional** — the website works fully
with manual entry without it.

## What it does — and all it does

- Reads your **own** League client's champ select / live-game state through Riot's official local
  **League Client (LCU)** and **Live Client Data** APIs — read-only.
- Serves that state as JSON on `http://127.0.0.1:8396` so the LoL Counter Picker tab **in your own
  browser** can read it (same machine only).

## What it does NOT do

- It never clicks, locks, or automates anything in the League client.
- It never sends your data anywhere except your own browser tab on `localhost`.
- It has no auto-start, no background service, no telemetry. Close the window and it's gone.

The entire program is [one short Python file](bridge.py) — read it yourself.

## Build it yourself

Every release is built from this exact source by GitHub Actions (see
[`.github/workflows/build.yml`](.github/workflows/build.yml)) — a reproducible, public build:

```
pip install pyinstaller
pyinstaller --onefile --console --name CounterPickerCompanion --icon companion.ico bridge.py
```

The result is `dist/CounterPickerCompanion.exe`.

## License

MIT — see [LICENSE](LICENSE).

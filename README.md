# BDAG GPU miner

A small GPU miner for the BDAG Community chain (chain ID 1404): one OpenCL kernel, a stratum client in
Python, and an optional tray icon with a widget that shows how much you have mined.

Polski opis jest [niżej](#po-polsku).

- **Own kernel.** `bdag_scrypt.cl` is written from scratch: scrypt (N=1024, r=1, p=1) with the network's
  post-mix change, and a "lookup gap" that keeps only every n-th scratchpad row.
- **Tunes itself.** On first start it measures a few settings on your card (about 20 seconds) and keeps the
  fastest.
- **Checks itself.** Before mining, the card's results are compared with a slow reference hash on the CPU.
  If the driver computes something else, the miner stops instead of sending bad shares.
- **Stays out of the way.** Mining pauses while a game runs (League of Legends by default) and resumes
  afterwards.
- **Restarts itself if it hangs.** After Windows sleep a graphics driver can leave the miner stuck. If mining
  makes no progress for 90 seconds, the app starts itself again (only the app, not your PC).
- **No fee.** Everything you mine goes to your address.
- **Open about what it sends.** See [What it sends](#what-it-sends).

## Measured

| Card | Hashrate | Settings found |
|---|---|---|
| AMD Radeon RX 9060 XT 16 GB | 1.06–1.09 MH/s | lookup gap 3, batch 4096 |

That is the only card it has been run on so far. Results from other cards (run
`python gpuminer.py --benchmark`) are welcome.

## Download (Windows app)

1. Download `BDAG-Miner-win64.zip` from the [Releases](../../releases) page and unpack it anywhere.
2. Run `BDAG Miner.exe`. The first time it asks for your 0x payout address.

No Python needed. Settings and the log are kept in `%LOCALAPPDATA%\BDAG Miner` (tray menu → "Open settings
folder").

**Antivirus.** The app is not code-signed, so Windows SmartScreen may show "Windows protected your PC" the
first time; choose "More info" → "Run anyway". Some antivirus programs flag every coin miner as a
"potentially unwanted application", whatever it does. Windows Defender found nothing in this build when it
was made. If you would rather not trust a ready-made .exe, run it from source as described below: it is
the same code, and `build.cmd` builds the same app.

## Run from source (Windows)

1. Install [Python 3.10 or newer](https://www.python.org/downloads/) and tick "Add python.exe to PATH".
2. Download this repository and run `install.cmd`. It creates a private Python environment in `.venv`
   and installs `pyopencl`, `numpy`, `pystray` and `pillow`.
3. Run `start-miner.cmd`. The first time it asks for your 0x payout address.

The miner then lives in the system tray (next to the clock). Left click shows or hides the widget; right
click opens the menu with pause and quit.

OpenCL comes with the normal AMD, NVIDIA and Intel graphics drivers; there is nothing extra to install.

## Command line

```
python gpuminer.py 0xYourAddress                 mine on the default pool
python gpuminer.py 0xYourAddress --power 60      use the card 60% of the time
python gpuminer.py --benchmark                   measure your card, no pool connection
python gpuminer.py --list-devices                show the GPUs OpenCL can see
python gpuminer.py --help                        all options
```

The command-line miner should also run on Linux (`pip install -r requirements.txt`); that has not been
tested. Game detection and the tray app are Windows-only.

## Settings (`config.json`, created on first start)

| Key | Meaning | Default |
|---|---|---|
| `address` | payout address | asked on first start |
| `pool`, `port` | stratum pool | `england.bdag-us.org`, `3334` |
| `backup_pool`, `backup_port` | second pool, used while the main pool gives no work for 20 s; the miner returns by itself after 45 s of steady work on the main pool | empty (off), `3334` |
| `power` | share of time the card works, in percent | `100` |
| `game_power` | the same while a game runs; `0` pauses | `0` |
| `max_temp` | keep the card's core and memory at or under this many °C by lowering power; `0` = off (AMD: core and memory, Nvidia: core only) | `0` |
| `games` | process names that count as a game | `["League of Legends.exe"]` |
| `lang` | `en` or `pl`; empty follows the system | empty |
| `usage_ping` | anonymous launch count, see below | `true` |

## What it sends

- **To the pool you chose:** your payout address and your shares. That is what mining is.
- **To the pool's statistics page** (BDAG-US only): your address, to read your balance for the widget.
- **To the project, once per start:** one request to `https://bdag.rodvid.pl/miner-ping` carrying the
  miner's version number and nothing else: no address, no hardware data, no identifier. It lets us count
  how many times the miner is started. Like any web request it reaches the server from your IP address.
  Switch it off in the tray menu ("Anonymous launch count"), with `"usage_ping": false` in `config.json`,
  or with `--no-ping` on the command line.

Nothing else leaves your computer.

## Pools

| Pool | Host | Notes |
|---|---|---|
| BDAG-US | `england.bdag-us.org`, `east.bdag-us.org`, `west.bdag-us.org`, `brazil.bdag-us.org` | default; the widget shows your balance from its statistics page |
| bdagexplorer | `eu.pool.bdagexplorer.com` | works; balance is not shown in the widget |

The two pools count difficulty differently (by a factor of 65,536). The miner knows both. For another pool,
try `--diff-scale 1` or `--diff-scale 65536` and watch whether shares are accepted.

## How it works

Scrypt fills a 128 KiB scratchpad per hash and then reads 1024 pseudo-random rows from it. On a GPU the
arithmetic is cheap and the memory traffic is not: on the card above, the arithmetic alone would reach
about 3.3 MH/s, while the plain algorithm reaches 0.74 MH/s. The kernel therefore keeps only every third
row and recomputes the missing ones, which cuts the writes to a third and reached 1.08 MH/s. The hash is
identical either way.

## Disclaimer

Mining uses electricity and loads your graphics card. Whether it pays off depends on the price of BDAG and
of your power. This is a community project with no warranty; it is not affiliated with any pool.

---

## Po polsku

Mała koparka GPU dla sieci BDAG Community (chain ID 1404): własny kernel OpenCL, klient stratum w Pythonie
oraz ikona przy zegarze z widżetem pokazującym wykopaną kwotę.

### Aplikacja (Windows)

1. Pobierz `BDAG-Miner-win64.zip` ze strony [Releases](../../releases) i rozpakuj w dowolnym miejscu.
2. Uruchom `BDAG Miner.exe`. Za pierwszym razem zapyta o adres 0x do wypłat.

Aplikacja nie jest podpisana cyfrowo, więc Windows może pokazać „System Windows ochronił ten komputer” —
wybierz „Więcej informacji” → „Uruchom mimo to”. Część antywirusów oznacza każdą koparkę jako „potencjalnie
niechcianą aplikację”, niezależnie od tego, co robi. Kto nie ufa gotowemu plikowi .exe, może uruchomić ten
sam kod ze źródeł (niżej).

### Ze źródeł (Windows)

1. Zainstaluj [Pythona 3.10 lub nowszego](https://www.python.org/downloads/) i zaznacz „Add python.exe to PATH”.
2. Pobierz repozytorium i uruchom `install.cmd`.
3. Uruchom `start-miner.cmd`. Za pierwszym razem zapyta o adres 0x do wypłat.

Koparka siedzi potem w zasobniku przy zegarze. Lewy klik pokazuje lub chowa widżet, prawy otwiera menu
(pauza, zakończ).

### Co robi sama

- **Stroi się:** przy pierwszym starcie przez ok. 20 sekund mierzy ustawienia na Twojej karcie.
- **Sprawdza się:** przed kopaniem porównuje wyniki karty z hashem kontrolnym liczonym na procesorze.
- **Ustępuje grom:** na czas meczu League of Legends pauzuje, potem wznawia. Inne gry dopiszesz w
  `config.json` w polu `games`; `game_power` ustawia moc w trakcie gry (0 = pauza).
- **Sama się podnosi:** po uśpieniu Windowsa sterownik karty potrafi zawiesić koparkę. Jeśli przez 90 sekund
  nic nie liczy, program uruchamia się od nowa (sam program, nie komputer).
- **Bez prowizji:** wszystko, co wykopiesz, trafia na Twój adres.
- **Co wysyła:** udziały do wybranej puli, zapytanie o saldo do jej strony statystyk oraz — raz przy
  starcie — jedno zapytanie do `bdag.rodvid.pl/miner-ping` z samym numerem wersji (bez adresu, bez danych
  o sprzęcie, bez identyfikatora), żebyśmy mogli policzyć uruchomienia. Wyłączysz to w menu przy zegarze
  („Anonimowy licznik uruchomień”) albo wpisem `"usage_ping": false` w `config.json`.

### Zastrzeżenie

Kopanie zużywa prąd i obciąża kartę. Opłacalność zależy od ceny BDAG i prądu. Projekt społecznościowy, bez
gwarancji, niezwiązany z żadną pulą.

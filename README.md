# RegioJet sledovač miest → Discord

Skript sleduje spoje z `config.json` a posiela upozornenia do Discordu (`@everyone`).

## 1. Prvé nastavenie
1. Vytvorte **verejný** GitHub repozitár a nahrajte: `regiojet_watch.py`, `config.json`, `classes.json`, `README.md` a `watch.yml` do `.github/workflows/watch.yml`.
2. Settings → Secrets and variables → Actions → New secret: `DISCORD_WEBHOOK_URL` (adresa webhooku z Discordu). Voliteľne `DISCORD_MENTION` (predvolene `@everyone`).
3. Actions → watch → Run workflow. Ďalej sa reťazí samo.
4. **Webhook nikdy nevkladajte do súborov ani screenshotov.**

## 2. Pridanie / úprava / odstránenie spoja
Upravte `config.json` na GitHube (ceruzka → Commit). Zmena sa prejaví do cca 5 minút.

- **Pridať:** pridajte blok do `watches`.
- **Vypnúť:** `"enabled": false`. **Odstrániť:** zmažte blok.
- `url` = všeobecný odkaz zo stránky RegioJetu (`.../reservation/fare/there?routeId=...`). Odkaz na triedu si skript poskladá sám.
- `name` musí byť pre každý spoj iný.

### Polia
| pole | povinné | význam |
|---|---|---|
| `name` | áno | názov v upozorneniach |
| `url` | áno | odkaz na spoj |
| `class` | áno | `relax`, `standard`, `lowcost`, `business` (číselník v `classes.json`) |
| `mode` | nie | `all` (predvolené), `seats`, `singles` |
| `seats` | pri `seats` | `{"5": [94, 88]}` |
| `cars` | nie | obmedzenie na vozne, napr. `[4, 5]` |
| `exclude` / `include` | nie | ručný zásah pri `singles` (zvyčajne netreba) |
| `alert_new_car` | nie | `false` vypne upozornenie na nový vozeň |
| `enabled` | nie | `false` = vypnuté |

### Režimy
- **all** – každé voľné miesto zvolenej triedy.
- **seats** – len vypísané sedadlá.
- **singles** – *len pre Relax.* Nič nevypisujete: skript si vozne a samostatné sedadlá (jeden stĺpec bez suseda, len sedadlá sledovanej triedy) rozpozná z obrázka rozloženia vozňa a **automaticky vynechá sedadlá oproti sebe pri stole**. Overené na reálnych rozloženiach vozňov 4 a 5.

### Príklady blokov
Všetko voľné v Standarde:
```json
{ "name": "Standard všetko", "url": "https://regiojet.sk/reservation/fare/there?routeId=...&fromStationId=...&toStationId=...&tariffs=REGULAR", "class": "standard", "mode": "all" }
```
Relax, len samostatné sedadlá (automaticky):
```json
{ "name": "Relax jednotky", "url": "...", "class": "relax", "mode": "singles" }
```
Relax jednotky len vo vozňoch 4 a 5:
```json
{ "name": "Relax 4+5", "url": "...", "class": "relax", "mode": "singles", "cars": [4, 5] }
```
Konkrétne sedadlá:
```json
{ "name": "Moje sedadlá", "url": "...", "class": "relax", "mode": "seats", "seats": { "5": [94, 88], "4": [45] } }
```
Low cost, všetko, bez upozornení na nový vozeň:
```json
{ "name": "Low cost", "url": "...", "class": "lowcost", "mode": "all", "alert_new_car": false }
```
Ručný zásah pri `singles` (ak by rozpoznanie stola zlyhalo):
```json
{ "name": "Relax opravené", "url": "...", "class": "relax", "mode": "singles", "exclude": { "5": [24] }, "include": { "4": [65] } }
```
Dočasne vypnutý spoj:
```json
{ "name": "Pozastavené", "url": "...", "class": "relax", "mode": "all", "enabled": false }
```

## 3. Číselník tried (`classes.json`)
Každá trieda má `label`, `short` (názov v upozorneniach), `key` (kľúč RegioJetu) a `overene`.
- **Relax = `C1` – overené.**
- Standard `C0` a Low cost `TRAIN_LOW_COST` sú **odhady**. Ak skript napíše „trieda sa v spoji nenašla", otvorte na RegioJete výber sedadiel danej triedy a z odkazu skopírujte hodnotu `seatClassKey=...` do `key`.
- Business = `C2` (zistené z odpovede RegioJetu).

## 4. Správy v Discorde
- **Sledovanie spustené** (bez pingu) – zoznam vozňov s typmi, pri `singles` aj sledované sedadlá a tie pri stole, ktoré sa vynechali.
- **Voľné už teraz! / Uvoľnené miesto!** (s pingom).
- **NOVÝ VOZEŇ N v spoji: typ** (s pingom) – príde **vždy**, pri každom spoji a bez ohľadu na sledovanú triedu. Typ: Low cost, Standard, Čisto Relax, Relax s Businessom (alebo Business). Ak je kľúč neznámy, vypíše sa aj on. Pri prvom spustení trasy sa len zapamätajú existujúce vozne.
- Chyby konfigurácie a varovania chodia bez pingu.

## 5. Lokálne testovanie
```
export DISCORD_WEBHOOK_URL='...'
python3 regiojet_watch.py --check-config
python3 regiojet_watch.py --test
python3 regiojet_watch.py --discover
python3 regiojet_watch.py --once
```
`--discover` vypíše vozne, ich typ, rozpoznané samostatné sedadlá, sedadlá pri stole a uloží `layout_*.svg`.

## Telegram namiesto Discordu (alebo popri ňom)
Skript posiela upozornenia na Telegram, ak sú nastavené secrety `TELEGRAM_BOT_TOKEN` a `TELEGRAM_CHAT_ID`. Discord (`DISCORD_WEBHOOK_URL`) je voliteľný; funguje aj jeden, aj obidva naraz.
1. V Telegrame otvorte `@BotFather`, napíšte `/newbot`, zvoľte názov a dostanete **token** (`123456:ABC...`).
2. Otvorte svojho nového bota a pošlite mu hocijakú správu (napr. `ahoj`).
3. V prehliadači otvorte `https://api.telegram.org/bot<TOKEN>/getUpdates` (za `<TOKEN>` dajte svoj token). V odpovedi nájdite `"chat":{"id":123456789` – to číslo je **chat id**.
4. GitHub → Settings → Secrets and variables → Actions → pridajte `TELEGRAM_BOT_TOKEN` a `TELEGRAM_CHAT_ID`.
5. Upozornenia s pingom prídu so zvukom (🔔), informatívne správy („sledovanie spustené") potichu.
Token ani chat id nevkladajte do súborov ani screenshotov.

## 6. Zastavenie
Actions → watch → zrušte beh a vypnite workflow (`⋯` → Disable workflow), alebo zmažte repozitár.

## 7. Riešenie problémov
- „stoly sa nenašli" / zlé sedadlá pri `singles`: spustite `--discover`, skontrolujte výpis a pošlite súbor `layout_*.svg`; dovtedy použite `exclude`.
- „rozloženie sa nepodarilo načítať": sedadlá toho vozňa sa zatiaľ nesledujú, skript to skúša ďalej.
- „cancelled" behy v Actions sú normálne (reťazenie).

## 8. Poznámky
- Rozpoznanie stolov je odhad podľa tvarov a farieb v obrázku rozloženia a overené je len na vozňoch 4 a 5 tohto spoja – pri inom type vozňa si po prvom spustení skontrolujte správu „sledovanie spustené".
- Používanie neoficiálneho API a GitHub Actions na takéto účely je v šedej zóne podmienok; používate na vlastné riziko.

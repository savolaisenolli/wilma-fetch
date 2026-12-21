# wilma-fetch

Hakee lasten tiedot **Wilmasta** (Visma InSchool) ja tallentaa ne paikallisesti
luettavaan muotoon. Skripti hakee datan suoraan HTTP:llä (ei pyöritä selainta) ja
jäsentää Wilman sivut. Toimii millä tahansa Wilma-instanssilla — koulusi osoite ja
lapset annetaan ympäristömuuttujina, mitään ei ole kovakoodattu.

> Epävirallinen apuväline omien lastesi tietojen lukemiseen omilla tunnuksillasi.
> Ei liity Vismaan. Käytä vastuullisesti ja omien tunnustesi puitteissa.

## Miksi tämä on olemassa

Wilman oma sovellus on kömpelö, kun pitää seurata useamman lapsen asioita: viestit,
kokeet, lukujärjestykset ja tiedotteet ovat eri näkymissä ja kunkin lapsen takana
erikseen. Tämä työkalu hakee **kaiken kerralla yhteen paikkaan**, josta sen voi lukea
tai kysellä nopeasti — myös tekoälyavustajalla (esim. Claude). Näin ei tarvitse
klikkailla Wilmaa läpi joka kerta, vaan esim. "mitä kokeita ensi viikolla" selviää
yhdellä kyselyllä.

**Ajatuksena on peilata data Cloudflare D1:een.** Haku ajetaan ajastetusti (GitHub
Actions) ja tulos viedään **Cloudflare D1** -kantaan (serverless-SQLite). D1 on
**ilmainen anteliaaseen rajaan asti** — pieni perhekäyttö mahtuu reilusti ilmaistasolle
(ilmaisplanissa mm. useamman gigan tallennustila ja kymmeniätuhansia kirjoituksia
vuorokaudessa; tarkista nykyiset rajat [Cloudflaren hinnoittelusta](https://developers.cloudflare.com/d1/platform/pricing/)).
Näin saat aina ajantasaisen, **mistä tahansa kyseltävän peilin** Wilman tiedoista
ilman että kirjaudut Wilmaan joka kerta — ja tekoälyavustaja voi lukea tuoreimmat
suoraan D1:stä (esim. Cloudflaren MCP:llä). D1-vienti on silti **valinnainen**: ilman
Cloudflare-asetuksia työkalu toimii pelkästään paikallisesti (SQLite + Markdown + JSON).

## Mitä haetaan
- **Viestit** (otsikko/lähettäjä/pvm + koko runko)
- **Tiedotteet** (`/news`, tuoreimmat; raja `WILMA_NEWS_LIMIT`)
- **Kokeet** (tulevat + menneet, menneissä arvosanat)
- **Suoritukset** (arvosanat)
- **Tuntimerkinnät**
- **Lukujärjestys** (valinnainen, julkisesta ICS-token-syötteestä)

## Tietokanta säilyy ja päivittyy
Kanta **ei tyhjene** ajojen välissä. Viestit ja tiedotteet **kertyvät** (lisätään
avaimella; vanhat säilyvät, jo haettuja viestirunkoja ei haeta uudestaan). Kokeet,
arvosanat ja lukujärjestys ovat nykytilaa, joten ne **korvataan** per lapsi joka ajolla.

- **Normaali ajo** on inkrementaalinen: hakee vain viime päivien uudet viestit
  (`WILMA_SYNC_DAYS`, oletus 3) ja lisää ne kantaan.
- **Täyshaku** hakee koko historian kantaan: `./.venv/bin/python fetch_wilma.py --full`
  (tai aseta `WILMA_FULL_SYNC=1`). Aja tämä **ensin** kerran, niin kanta täyttyy;
  sen jälkeen normaali ajo pitää sen ajan tasalla.

## Käyttöönotto

1. **Kopioi asetukset:**
   ```bash
   cp .env.example .env
   ```
   Täytä `.env`:
   - `WILMA_BASE` — koulusi Wilma-osoite, esim. `https://kaupunki.inschool.fi`
     (näet sen selaimen osoiteriviltä kun olet kirjautunut Wilmaan).
   - `WILMA_USERNAME`, `WILMA_PASSWORD` — huoltajan Wilma-tunnukset.
   - `WILMA_CHILDREN` — lapset JSON-listana. Vaihtoehtoisesti `cp children.example.json children.json` ja muokkaa sitä.

   **Lapsen `role`:** kirjaudu Wilmaan, valitse lapsi, ja katso selaimen osoiteriviltä
   osa `/!04120000/` — `role` on tuo numero ilman huutomerkkiä.

2. **Asenna riippuvuudet:**
   ```bash
   python3 -m venv .venv
   ./.venv/bin/pip install -r requirements.txt
   ```

## Ajo
```bash
./run.sh
```
tai `./.venv/bin/python fetch_wilma.py`

## Tulokset
- `wilma_data.db` — SQLite-kanta (kysele esim. `sqlite3 wilma_data.db`)
- `export/<lapsi>.md` — ihmisluettava kooste per lapsi
- `export/wilma.json` — koko data JSONina

```bash
sqlite3 wilma_data.db "SELECT child, date, subject, grade FROM exams WHERE status='mennyt' ORDER BY date DESC LIMIT 20;"
```

## Lukujärjestys (valinnainen)
Luo `lukujarjestykset.json` (ks. `lukujarjestykset.example.json`). ICS-linkin saa:
Wilma → Työjärjestys → *Vie kalenteriin* → kopioi linkki. Ilman tiedostoa
lukujärjestys ohitetaan.

## Pilvi: GitHub Actions (valinnainen)
`.github/workflows/fetch.yml` voi ajaa haun ajastetusti ja viedä datan Cloudflare
D1 -kantaan. Konfigurointi **GitHub-secreteillä** (Settings → Secrets and variables → Actions):

| Secret | Pakollinen | Selitys |
|---|---|---|
| `WILMA_BASE` | kyllä | Wilma-osoite |
| `WILMA_USERNAME`, `WILMA_PASSWORD` | kyllä | tunnukset |
| `WILMA_CHILDREN` | kyllä | lapset JSONina |
| `WILMA_ICS_JSON` | ei | `lukujarjestykset.json`:n sisältö |
| `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`, `D1_DATABASE_ID` | ei | vain jos käytät D1-vientiä |

Jos et käytä Cloudflare D1:tä, jätä sen secretit asettamatta — vientivaihe ohitetaan.
Säädä ajastus (cron) workflow-tiedostossa. Ajastettu ajo on inkrementaalinen; koko
historian saa kantaan laukaisemalla workflow'n käsin (**Run workflow**) ja valitsemalla
**full = true**.

## Tietosuoja
- Skripti ei tallenna eikä tulosta salasanaa. `.env`, `children.json`,
  `lukujarjestykset.json`, `wilma_data.db` ja `export/` ovat `.gitignore`ssa.
- Repo sisältää vain geneerisen koodin — omat tietosi jäävät vain `.env`:iin /
  `children.json`:iin paikallisesti ja GitHub-secretteihin.
- Haku tapahtuu vain kun ajat sen itse (tai ajastettuna, jos otat workflow'n käyttöön).

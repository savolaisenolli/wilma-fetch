# Sanasto

Projektin domain- ja arkkitehtuuritermit. Syvät moduulit nimetään tässä.

## Domain

- **Lapsi (child)** — yksi oppilas, avaimella `key`. Wilmassa `role`-tunnus.
  Lapset annetaan asetuksissa (`WILMA_CHILDREN` / `children.json`).
- **Osio (section)** — yksi haettava tietolaji: viestit, tiedotteet, kokeet,
  arvosanat, lukujärjestys (tunnit), tuntimerkinnät. Ks. moduuli **Section**.
- **Kertyvä osio** — viestit ja tiedotteet: kanta säilyttää vanhat, uudet
  lisätään (upsert). Tunnistetaan jo haetut id:t (`INCREMENTAL`).
- **Nykytilaosio** — kokeet, arvosanat, tunnit, tuntimerkinnät: Wilma palauttaa
  aina täydet, joten lapsen rivit korvataan joka ajolla.

## Arkkitehtuuri (syvät moduulit)

- **`schema` (kannan skeema)** — *seam* kannan muodolle. Omistaa jokaisen taulun
  sarakkeet, tyypit, avaimet ja päivitystavan YHDESSÄ paikassa. `create_sql`,
  `insert_sql`, `select_sql`, `drop_create_sql` ja rivien monikot johdetaan tästä.
  *Leverage:* sekä `fetch_wilma` että `upload_d1` saavat skeemansa samasta
  lähteestä. *Locality:* uusi sarake lisätään vain tänne.
- **`SyncWindow` (hakuikkuna)** — omistaa haun laajuuden (täys- vai
  inkrementaalihaku, mistä päivästä alkaen). `keep(timestamp)` on sen rajapinta.
  Parsereille annetaan ikkuna argumenttina — ei lueta globaaleja.
- **`Wilma` (kirjautunut istunto)** — syvä moduuli HTTP:n päällä. Rajapinta
  `get_json` / `get_soup` piilottaa JSON-dekoodauksen, HTML-jäsennyksen ja
  kirjautumissivun tunnistuksen. Testeissä korvataan `Mock`illa (kaksi
  *adapteria* → *seam* on aito).
- **`Section` (osiorekisteri)** — sitoo yhden osion parserin, kohdetaulun ja
  rivimuunnokset (`to_row` / `from_row`) yhteen. Koko putki (haku, tallennus,
  luku, vienti) iteroi `SECTIONS`-listaa. Markdown-näkymä (`write_markdown`) on
  tahallaan rekisterin ulkopuolella: se on epäsäännöllinen esitysmoduuli.

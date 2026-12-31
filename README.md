# rp-scraper

Scarica ogni giorno i risultati delle corse GB e li importa nel database tramite un bridge PHP.
Gira interamente su **GitHub Actions**: nessun server da gestire.

## Come funziona

- **Giornaliero** (una volta al giorno, orario variabile): scarica le gare di **ieri**,
  quando risultati e prezzi Betfair sono definitivi.
- **Recupero archivio** (una volta al giorno, orario variabile): scarica **un giorno** di archivio,
  dal più recente al più vecchio, fino al 28/05/2026.
- **Ritmo umano**: 40-120 secondi tra una pagina e l'altra, più una pausa di 3-8 minuti
  ogni 8-15 pagine. Una giornata di corse richiede circa un'ora.
- Al primo blocco (HTTP 406) l'esecuzione si ferma, il job risulta fallito e GitHub manda un'email.
- Lo stato (giorni completati, tentativi, giorni saltati) è in `state/state.json`
  e viene aggiornato automaticamente dopo ogni esecuzione.

## Struttura

| Percorso | Contenuto |
|---|---|
| `.github/workflows/rpscrape.yml` | quando e cosa eseguire |
| `config/fork_commit.txt` | versione fissata del fork rpscrape-community |
| `config/race.patch` | correzioni a `race.py` (tipo di gara, abbinamento Betfair) |
| `config/user_settings.toml` | campi del CSV e ritmo delle richieste |
| `src/run.py` | orchestratore: sceglie le date, scarica, importa, aggiorna lo stato |
| `src/human_rpscrape.py` | avvia il fork aggiungendo le pause lunghe |
| `src/rp_csv_importer.py` | invia le gare al bridge |
| `state/state.json` | avanzamento |

## Secrets richiesti

In *Settings → Secrets and variables → Actions*:

- `RP_BRIDGE_URL` — indirizzo completo del bridge
- `RP_BRIDGE_SECRET` — il secret del bridge

## Lancio manuale

*Actions → rpscrape → Run workflow*: si può scegliere la modalità ed eventualmente una data precisa.

## Passare a 2 sessioni di recupero al giorno

In `.github/workflows/rpscrape.yml` aggiungere una seconda riga `cron` sotto `schedule`
e aggiungere la stessa riga in `BACKFILL_CRONS` (una per riga).

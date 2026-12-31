#!/usr/bin/env python3
"""
human_rpscrape.py
─────────────────
Avvia scripts/rpscrape.py del fork rpscrape-community con un ritmo "umano".

  - La pausa normale tra una richiesta e l'altra la gestisce il fork stesso
    (min_interval + jitter in settings/user_settings.toml: 40-120 secondi).
  - In più, ogni 8-15 richieste, questo script aggiunge una pausa lunga
    di 3-8 minuti, come una persona che si allontana un momento.

Il file viene copiato dal workflow nella cartella scripts/ del fork e lanciato
da lì con gli stessi argomenti di rpscrape.py, ad esempio:

    python human_rpscrape.py -d 2026/12/15 -r gb

Con la variabile d'ambiente RP_NO_LONG_BREAKS=1 le pause lunghe vengono saltate
(utile solo per prove manuali).
"""

import os
import random
import runpy
import sys
import time

BREAK_EVERY_REQUESTS = (8, 15)    # una pausa lunga ogni N richieste (N casuale)
BREAK_SECONDS = (180, 480)        # durata della pausa lunga (3-8 minuti)


def install_long_breaks():
    import utils.network as network

    client_class = network.NetworkClient
    original_get = client_class.get
    state = {'count': 0, 'next': random.randint(*BREAK_EVERY_REQUESTS)}

    def get_with_breaks(self, *args, **kwargs):
        state['count'] += 1
        if state['count'] >= state['next']:
            pause = random.uniform(*BREAK_SECONDS)
            print(f'[ritmo umano] pausa lunga di {pause / 60:.1f} minuti', file=sys.stderr, flush=True)
            time.sleep(pause)
            state['count'] = 0
            state['next'] = random.randint(*BREAK_EVERY_REQUESTS)
        return original_get(self, *args, **kwargs)

    client_class.get = get_with_breaks


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    os.chdir(here)
    if here not in sys.path:
        sys.path.insert(0, here)

    if os.environ.get('RP_NO_LONG_BREAKS') != '1':
        install_long_breaks()

    target = os.path.join(here, 'rpscrape.py')
    sys.argv = [target] + sys.argv[1:]
    runpy.run_path(target, run_name='__main__')


if __name__ == '__main__':
    main()

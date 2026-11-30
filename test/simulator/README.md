# WN90LP-Simulator

Ersetzt die Ecowitt WN90LP am RS485 eines OpenKNX-Geräts (UP1/REG1-GW-RS485) für Tests – über einen
USB-RS485-Adapter am Entwicklungsrechner. Damit lassen sich Werte und Fehlerfälle erzeugen, die mit der echten Station
im Haus nicht gehen (Regen, Überlauf, ungültige Werte, Grenzwerte, Ausfälle, Timeouts).

Protokoll nach `doc/WN90LP ModbusRTU_V1.0.5_En.pdf`: FC 0x03/0x06, Exceptions 01/02/03/08 (08 bei CRC-Fehler),
Sonderkommando `FD FD FD`, Datenregister 0x0160–0x016E, Messregister 0x9C92–0x9C9A. Wie die echte Station übernimmt
der Simulator neue Werte nur alle 8,75 s in die Register (Wind, Böe, Richtung alle 2 s) – abschaltbar mit `interval 0`.

## Aufbau

- Station vom RS485 des Geräts abklemmen, Adapter A/B an A/B des Geräts. Masse läuft über USB, wenn Gerät und Adapter
  am selben PC hängen.
- **A/B ist je nach Hersteller vertauscht beschriftet.** Kommen im Log nur Telegramme wie `23 FA .. FE FA ..`
  („andere Adresse/Müll“) im 2-s-Takt an, A und B tauschen.
- Getestet mit CH340 + MAX485 (Adapter der Station, Richtungsumschaltung automatisch).

## Bedienung

Benötigt Python 3 mit pyserial.

```
python wn90lp_sim.py serve COM50 --log sim.log    # starten; Steuerung über 127.0.0.1:5090
python wn90lp_sim.py cmd "set temp 25" "stat"     # Befehle an den laufenden Simulator
python wn90lp_sim.py cmd help                     # alle Befehle
python wn90lp_sim.py sniff COM50                  # nur mitlesen (z. B. Gerät <-> echte Station)
python wn90lp_sim.py selftest                     # Protokoll gegen die Beispiele des Datenblatts
```

Jede Antwort endet mit `OK` oder `ERR <Grund>`; `cmd` endet bei `ERR` mit Exit-Code 1.

| Befehl | Wirkung |
|---|---|
| `set <q> <wert>` | Messwert in physikalischer Einheit; q: `light uvi temp hum wind gust dir press rain` |
| `raw <q> <wert>` / `inv <q\|all>` | Registerwert roh / ungültig (0xFFFF) |
| `rain add <mm>` / `rain rate <mm/h>` / `rain reset` | Regen zufügen / laufend / Zähler 0 (Stromausfall der Station) |
| `interval 0\|1` | Register sofort bzw. im Takt der Station aktualisieren |
| `offline 1` | keine Antworten (Station abgezogen) |
| `delay <ms>` / `exc <code>` / `crc 1` / `drop <%>` | Antwort verzögern / Exception / falsche CRC / zufällig nicht antworten |
| `addr` / `baud` / `id` / `fc6 doc\|std` | Konfiguration, Antwortformat FC 06 |
| `stat` / `stat reset` | Anfragen je Register mit letztem Intervall (prüft das Polling der Firmware) |
| `status` / `log 1` / `defaults` | Zustand / Telegramme ausgeben / Grundzustand |

Der Regenzähler 0x016E zählt in 0,01 mm und läuft bei 655,35 mm über, 0x016C zählt in 0,1 mm.

## Hinweise

- Datenblatt Beispiel 2 nennt als Payload-Größe 0x10 für 9 Register; richtig (und so umgesetzt) sind 0x12 Byte.
- Die Firmware fragt jedes Register einzeln ab: alle 20 s, Wind und Böe alle 5 s. Bei fehlender Antwort wartet sie
  2 s (Timeout) – dann kommt alle 2 s eine Anfrage.

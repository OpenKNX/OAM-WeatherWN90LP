# Testhinweise: OAM-WeatherWN90LP

Wofür: Wissen zum praktischen Test dieser Applikation am echten Gerät – für Menschen und für Claude Code (Plugin
`openknx-test`). Allgemeines steht im Plugin, Aufbau-Spezifisches im eigenen Prüfstand.

## Überblick

- Module: Logic (99 Kanäle, KO 100–396), WN90LP (W90, KO 20–85), BI (ab KO 400), BTN (ab KO 405), SENS (ab KO 460),
  FileTransfer, ConfigTransfer
- Hardware: UP1-GW-RS485, REG1-GW-RS485 (RP2040, RS485 über SerialPIO), PiPico-Testaufbau
- Zwei Applikationen aus demselben Code: Release `$A128` und Dev `$A129` – Wechsel macht das Gerät unkonfiguriert

## Vorbereitung

- Echte WN90LP am RS485 (Modbus-Adresse 144, 9600 8N1). Ohne Station: „Station aktiv“ = 0, keine Messwerte.
- Messwerte kommen verzögert: Station aktualisiert alle 8,75 s (Wind 2 s), Firmware fragt alle 20 s (Wind 5 s) ab.
- Release-Firmware schreibt keine Sensorwerte auf die Konsole – Beobachtung nur über den Bus (bzw. Dev-Build).

## Prüfschritte

- **Alarm ohne Zyklus:** Alarmgrenze unter/über den Istwert legen, „Zyklisch senden = nicht senden“ → Alarm-KO genau
  einmal je Start, keine Wiederholung (≥ 10 min mitschneiden).
- **Senden bei Änderung = Nein:** Messwert-KO sendet nicht, antwortet aber auf Lesen.
- **Luftfeuchte DPT 5.001:** KO 1 Byte, Telegramm 1 Byte.
- **Luftdruck Schwelle 5 Pa:** liegt unter der DPT-9-Auflösung (~82 Pa bei 96 kPa) → keine gleichen Werte hintereinander.
- **Kalibrierung + Min/Max:** Temperatur +1 K → Wert, Min, Max gleich kalibriert.
- **Min/Max-Reset:** Helligkeit per Taschenlampe hochtreiben (> 20 000 lx), dann Reset.
- **Regenmenge:** über „Regenmenge setzen“ (DPT 14) setzen, Neustart, Wert muss bleiben; „zurücksetzen“ mit 1.
- **Timeout Regenerkennung = nicht senden:** Regenrate darf nie zyklisch kommen.
- **Stationsausfall:** Stationskabel ab → nach ~50 s „Station aktiv“ = 0 (dann zyklisch), keine Messwerte; nach
  Einstecken kommen Messwerte ~20 s vor „aktiv = 1“.

## Konsole

`v`, `i` (PA, App `$A128`/`$A129`, Heap ~148 KiB frei mit LOG 99), `bcu`, `p` (Prog-Modus), `r`.
Kein eigener Befehl der Applikation (`wn90lp` ist leer).

## Fallen und Eigenheiten

- Regensensor (haptisch) reagiert drinnen weder auf Fingertippen noch auf Tropfen – Regen nur draußen oder mit
  Modbus-Simulator prüfbar.
- Wind und Windrichtung: Föhn auf kalt, 20–30 cm, je Seite ≥ 20 s (Windrichtung wird nur alle 20 s abgefragt).
  Richtung = woher der Wind kommt, bezogen auf die N-Markierung; von Westen angeblasen ≈ 260° (Prüfung > 255°, B1).
  Im Haus liefert die Station ohne Luftstrom eine zufällig schwankende Richtung bei Wind 0.
- Reset-KOs sollen nur auf 1 reagieren (Entscheid 2026-11-29). Stand 0.5.0: Min/Max-Reset reagiert auch auf 0 (Fehler),
  Regenmenge-Reset korrekt nur auf 1 – beim Test beide Werte schreiben.
- Firmware-Hash im Release kann vom Release-Commit abweichen, wenn vor dem Commit gebaut wurde.

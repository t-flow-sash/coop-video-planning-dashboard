# Vikunja-Hermes-Dialog, Slice B

Der Worker ist im Repository vorhanden und bleibt dormant. `install` kopiert nur die Unit und legt `restore-quarantine` an. Er erzeugt keinen `armed`-Marker und ruft weder `systemctl enable` noch `systemctl start` auf.

Host-Installation auf diesem System ist bewusst nicht Teil dieses Slices, solange ein paralleler Slice-A-Install `/etc/coop-gmail-vikunja` schreiben kann. Ohne diesen Konflikt bleibt der Installer trotzdem unarmed.

# Supervisor GUI

Un petit **superviseur graphique en Python** (Tkinter) pour lancer, arrêter et
surveiller des scripts/binaries. ✨

## Fonctionnalités
- Supervision de scripts bash ou binaires
- Démarrage, arrêt, redémarrage individuels ou en lot
- Vue sur état (nom, PID, uptime, CPU%, mémoire)
- Auto-restart en cas de crash (optionnel)
- Redémarrage auto si fichier surveillé modifié (optionnel)
- Sauvegarde de configuration en JSON
- Logs individuels par process
- Interface simple en **Tkinter**

## Installation
```bash
git clone https://github.com/ton_pseudo/supervisor-gui.git
cd supervisor-gui
pip install -r requirements.txt  # (vide, juste Python >=3.8 requis)
```

## Utilisation
```bash
python supervisor_gui.py supervisor_config.json
```

- Le fichier `supervisor_config.json` définit les processus à superviser.
- Un exemple est déjà inclus.

## Exemple de configuration
```json
{
  "log_dir": "logs",
  "processes": [
    {
      "name": "Exemple Sleep 10",
      "cmd": "/bin/sleep",
      "args": ["10"],
      "cwd": null,
      "env": {},
      "autostart": false,
      "autorestart_on_crash": false,
      "restart_on_change": false,
      "watch_files": [],
      "shell": false,
      "stop_timeout": 8
    }
  ]
}
```

## Licence
Distribué sous licence MIT – voir le fichier [LICENSE](LICENSE).

# Lecteur de QR codes PDF

Prototype local sans caméra. Le serveur rend les pages d’un PDF en images, puis décode les QR codes présents dans une zone sélectionnée.

## Installation

Python 3.10 ou supérieur est requis.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r qr_pdf/requirements.txt
```

## Lancement

```bash
python qr_pdf/server.py
```

Ouvrir `http://127.0.0.1:8765`. Le serveur écoute uniquement sur `127.0.0.1` et ne stocke les PDF que en mémoire pendant la session.

## Utilisation

1. Cliquer sur **Ouvrir un PDF** et sélectionner le document.
2. Faire glisser la page avec la souris ou la molette jusqu’à placer un QR code dans le cadre bleu fixe.
3. Cliquer sur **Décoder la sélection**.
4. Le texte décodé apparaît dans le panneau de droite et peut être copié.

Il est aussi possible de copier une image de QR code puis de la coller avec `Ctrl+V` dans la page. Le bouton **Copier l’image** copie la sélection capturée dans le presse-papiers.

## Tests

```bash
python -m unittest discover -s qr_pdf/tests -v
```

Les tests génèrent des QR codes et des PDF temporaires, puis vérifient le rendu et le décodage via l’API HTTP locale.

## API locale

- `POST /api/documents?name=<nom>` : corps PDF brut, retourne les pages rendues.
- `GET /api/documents/<id>/pages/<page>.png` : image d’une page.
- `POST /api/decode` : corps image PNG ou JPEG, retourne le texte décodé.
- `GET /api/health` : état du serveur.

# sg-extract

Convertit des relevés de compte Société Générale (PDF) en OFX 2.2, un fichier par PDF.

## Utilisation

```sh
uv run sg_extract.py data/ -o out/          # tout un répertoire
uv run sg_extract.py releve.pdf             # écrit releve.ofx à côté du PDF
```

`uv` installe les dépendances (`pdfplumber`, `click`) à la volée.

## Contrôles

Un OFX n'est écrit que si les opérations lues concordent avec le relevé :
totaux des débits et des crédits, et ancien solde + mouvements = nouveau solde.
Sinon le fichier est signalé en erreur et le code de sortie est non nul.
Un OFX déjà présent d'une exécution précédente n'est alors pas supprimé.

## Limites

- Les positions des colonnes sont fixes (`COLUMN_EDGES`) : un changement de mise
  en page du relevé demandera de les ajuster.
- `NAME` est limité à 32 caractères et `MEMO` à 255.

## Tests

```sh
uv run --with pytest --with pdfplumber --with click pytest
```

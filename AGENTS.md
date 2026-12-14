# Správa uploaderu

Na začátku každé práce si nejdřív načti a přečti
[společné pokyny a známé problémy v Olbrasoft/uploaders](https://github.com/Olbrasoft/uploaders/blob/main/AGENTS.md).
Z terminálu v tomto repozitáři spusť:

```bash
gh api repos/Olbrasoft/uploaders/contents/AGENTS.md --jq .content | base64 --decode
```

Centrální repozitář je soukromý. Pokud má tento terminál dočasný token jen pro
Arkados, použij pro čtení centrálního souboru výchozí přihlášení Olbrasoft
(`env -u GH_TOKEN -u GITHUB_TOKEN gh api repos/Olbrasoft/uploaders/contents/AGENTS.md --jq .content | base64 --decode`).
Potom pokračuj podle centrálních pokynů a místního README.

## Zdroj filmů

Proměnná repozitáře `SOURCE_PROVIDER` vybírá hostitele zdrojů: `sdilej`
(výchozí) nebo `fastshare`. FastShare potřebuje tajemství `FASTSHARE_EMAIL`,
`FASTSHARE_PASSWORD` a `FASTSHARE_SESSION_CACHE_KEY` (Fernet klíč). Relace se
ukládá šifrovaně do cache Actions a znovu se přihlašuje jen po jejím vypršení.
Každý hostitel má vlastní stav 429 (`state/source-login-cooldown`,
`state/fastshare-login-cooldown`), takže zablokované Sdílej FastShare nezdrží.

Zdroje FastShare mají ID `fastshare:<číslo>`. Řádky manifestu z neaktivního
hostitele se nenahrávají, ale dál blokují duplicity: identita filmu a jazykové
varianty, nahrané cíle, všechna známá ID zdrojů i živá kontrola názvu na
Přehraj.to platí pro oba hostitele.

## Kde běží

Produkce běží na serveru FORPSI `uploaders-2` jako služby
`marketa-trefilova-to-prehrajto@prepare`, `@continuous` a `@repair`
(viz `deploy/forpsi/README.md`). Workflow v GitHub Actions jsou vypnutá a
`AUTOMATION_ENABLED` je `false`; nikdy nepouštěj obě místa najednou proti
stejnému účtu Přehraj.to. Stav a body obnovy zůstávají v `main` na GitHubu.

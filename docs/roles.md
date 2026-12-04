# Roles

The server keeps one whitelist: `journal_roles.json` maps a record `kind` to the agents allowed to write it. There are six kinds, 128 distinct agents and 330 assignments, counted in `journal_roles.json` on 2026-12-04. The file is read at start; `JOURNAL_ROLES` overrides its path. An agent outside the list gets `ValueError` naming the field.

One agent may hold several kinds. One rule holds everywhere: the agent that writes a verdict does not write `fix` or `done` for the same work.

## Kinds

| kind | who may write | agents |
| --- | --- | --- |
| `verdict` | reviewers only | 36 |
| `finding` | researchers, scouts, critics, mode leads | 60 |
| `fix` | makers | 52 |
| `done` | makers | 49 |
| `state` | agents that hold `state` — 113 of the 128; the other 15 write only their own kinds | 113 |
| `decision` | mode leads | 20 |

`fix` and `done` overlap without being identical: office makers (`mailscout`, `crmkeeper`, `docsmith`, `bookkeeper`) hold `fix` only, `app2teamlead` holds `done` only. `gate=1` or `gate=2` records never collapse into a duplicate, even inside the 900 s window.

## Passport roles per mode

A passport belongs to one mode. Writing (`passport_create`, `passport_set_section`, `passport_set_sections`) is limited to that mode's writer; gating (`passport_gate`) to that mode's lead. Reading a passport (`passport_get`, `passport_status`, `passport_diff`, `passport_list`, `passport_export` markdown) is open to any agent. The export file snapshot is cancelled — markdown goes to the chat only. Eighteen modes, 18 distinct roles (`passport_store.py:73-94`).

| mode | writer | lead |
| --- | --- | --- |
| `mode-factory` | `modewriter` | `modeteamlead` |
| `appteam` | `appdesigner` | `appteamlead` |
| `siteteam` | `sitedesigner` | `siteteamlead` |
| `tenders` | `tenderwriter` | `tenderlead`, `tenderbid` |
| `hunt` | `hunter` | `huntlead` |
| `biteam` | `bitresearch` | `biteamlead` |
| `free` | `freedeveloper` | `freeteamlead` |
| `hy4` | `mimodeveloper` | `hy4teamlead` |
| `gitshow` | `modewriter` | `modeteamlead` |
| `appteam2` | `modewriter` | `modeteamlead` |
| `office` | `modewriter` | `officelead` |
| `hr` | `modewriter` | `modeteamlead` |
| `dash` | `modewriter` | `modeteamlead` |
| `gameteam` | `modewriter` | `modeteamlead` |
| `documents` | `modewriter` | `modeteamlead` |
| `teamlead` | `modewriter` | `modeteamlead` |
| `legal` | `modewriter` | `modeteamlead` |
| `avito` | `modewriter` | `modeteamlead` |

A passport created before the `mode` column existed is treated as `mode-factory`.

## Agent to kind

| agent | verdict | finding | fix | done | state | decision |
| --- | --- | --- | --- | --- | --- |
| `app2codereviewer` | yes | · | · | · | yes | · |
| `app2copywriter` | · | · | yes | yes | yes | · |
| `app2designer` | · | · | yes | yes | yes | · |
| `app2developer` | · | · | yes | yes | yes | · |
| `app2researcher` | · | yes | · | · | yes | · |
| `app2reviewer` | yes | · | · | · | yes | · |
| `app2scoutreviewer` | yes | · | · | · | yes | · |
| `app2teamlead` | · | yes | · | yes | yes | yes |
| `appcodereviewer` | yes | · | · | · | yes | · |
| `appcopywriter` | · | · | yes | yes | yes | · |
| `appdesigner` | · | · | yes | yes | yes | · |
| `appdeveloper` | · | · | yes | yes | yes | · |
| `apporacle` | · | · | · | · | yes | · |
| `appresearcher` | · | yes | · | · | yes | · |
| `appreviewer` | yes | · | · | · | yes | · |
| `appscoutreviewer` | yes | · | · | · | yes | · |
| `appteamlead` | · | yes | · | · | yes | yes |
| `avitocompliance` | · | · | yes | yes | yes | · |
| `avitocopy` | · | · | yes | yes | yes | · |
| `avitolead` | · | yes | · | · | yes | yes |
| `avitoprice` | · | · | yes | yes | yes | · |
| `avitopublisher` | · | · | yes | yes | yes | · |
| `avitoresearch` | · | yes | · | · | yes | · |
| `avitostats` | · | · | yes | yes | yes | · |
| `avitoverifier` | yes | · | · | · | yes | · |
| `bitai` | · | · | yes | yes | yes | · |
| `bitapp` | · | · | yes | yes | yes | · |
| `bitarch` | · | · | yes | yes | yes | · |
| `bitcritic` | yes | · | · | · | yes | · |
| `bitdesign` | · | · | yes | yes | yes | · |
| `biteamlead` | · | yes | · | · | yes | yes |
| `bitengineer` | · | · | yes | yes | yes | · |
| `bitresearch` | · | yes | yes | yes | yes | · |
| `bitreview` | yes | · | · | · | yes | · |
| `bitverify` | yes | · | · | · | yes | · |
| `bookkeeper` | · | yes | yes | · | · | · |
| `crmkeeper` | · | yes | yes | · | · | · |
| `dashai` | · | yes | yes | yes | yes | · |
| `dashapp` | · | yes | yes | yes | yes | · |
| `dashcritic` | yes | yes | · | · | yes | · |
| `dashdata` | · | yes | yes | yes | yes | · |
| `dashdesign` | · | yes | yes | yes | yes | · |
| `dashfront` | · | yes | yes | yes | yes | · |
| `dashlead` | · | yes | · | · | yes | yes |
| `dashrecon` | · | yes | yes | yes | yes | · |
| `dashreview` | yes | · | · | · | yes | · |
| `dashverify` | yes | · | · | · | yes | · |
| `developer` | · | · | yes | yes | yes | · |
| `diskcleancheck` | yes | · | · | · | yes | · |
| `diskcleancritic` | yes | yes | · | · | · | · |
| `diskcleaner` | · | · | yes | yes | yes | · |
| `diskcleanguard` | · | yes | · | · | yes | · |
| `diskcleanlead` | · | · | · | · | yes | yes |
| `diskcleanrecon` | · | yes | · | · | yes | · |
| `docsmith` | · | yes | yes | · | · | · |
| `dokanalyst` | · | yes | · | · | · | · |
| `doklead` | yes | yes | · | · | yes | yes |
| `dokreader` | · | yes | · | · | · | · |
| `dokverifier` | yes | · | · | · | · | · |
| `dokwriter` | · | · | yes | yes | · | · |
| `explore` | · | yes | · | · | · | · |
| `freedeveloper` | · | · | yes | yes | yes | · |
| `freereviewer` | yes | · | · | · | yes | · |
| `freeteamlead` | · | yes | · | · | yes | yes |
| `gameartist` | · | · | yes | yes | yes | · |
| `gamecodereviewer` | yes | · | · | · | yes | · |
| `gamedesigner` | · | · | yes | yes | yes | · |
| `gamedeveloper` | · | · | yes | yes | yes | · |
| `gamerecon` | · | yes | · | · | yes | · |
| `gamereviewer` | yes | · | · | · | yes | · |
| `gamescoutreviewer` | yes | · | · | · | yes | · |
| `gameteamlead` | · | yes | · | · | yes | yes |
| `gitshowlead` | · | yes | · | · | yes | yes |
| `hrcritic` | yes | yes | · | · | yes | · |
| `hrdocs` | · | · | yes | yes | yes | · |
| `hrlead` | · | yes | · | · | yes | yes |
| `hrprofile` | · | · | yes | yes | yes | · |
| `hrreviewer` | yes | · | · | · | yes | · |
| `hrsearch` | · | · | yes | yes | yes | · |
| `hrtracker` | · | · | yes | yes | yes | · |
| `hrwriter` | · | · | yes | yes | yes | · |
| `hunter` | · | yes | yes | yes | yes | · |
| `huntlead` | · | yes | · | · | yes | yes |
| `huntreviewer` | yes | · | · | · | yes | · |
| `hunttriage` | · | yes | · | · | yes | · |
| `hy4teamlead` | · | yes | · | · | yes | yes |
| `legalcontractor` | · | · | yes | yes | yes | · |
| `legalcritic` | yes | yes | · | · | yes | · |
| `legaldrafter` | · | · | yes | yes | yes | · |
| `legalresearcher` | · | yes | · | · | yes | · |
| `legaltax` | · | yes | yes | yes | yes | · |
| `legalteamlead` | · | yes | · | · | yes | yes |
| `legalverifier` | yes | · | · | · | yes | · |
| `mailscout` | · | yes | yes | · | · | · |
| `mimodeveloper` | · | · | yes | yes | yes | · |
| `mm3reviewer` | yes | · | · | · | yes | · |
| `modecritic` | yes | yes | · | · | yes | · |
| `moderesearcher` | · | yes | · | · | yes | · |
| `modeteamlead` | · | yes | · | · | yes | yes |
| `modeverifier` | yes | · | · | · | yes | · |
| `modewriter` | · | · | yes | yes | yes | · |
| `officecheck` | yes | yes | · | · | · | · |
| `officecritic` | yes | yes | · | · | · | · |
| `officelead` | · | yes | · | · | yes | yes |
| `readmewriter` | · | · | yes | yes | yes | · |
| `reporecon` | · | yes | · | · | yes | · |
| `reviewer` | yes | · | · | · | yes | · |
| `showcasedesigner` | · | · | yes | yes | yes | · |
| `showcasereviewer` | yes | · | · | · | yes | · |
| `sitecopywriter` | · | · | yes | yes | yes | · |
| `sitedesigner` | · | · | yes | yes | yes | · |
| `sitedeveloper` | · | · | yes | yes | yes | · |
| `sitemodulescout` | · | yes | · | · | yes | · |
| `siteresearcher` | · | yes | · | · | yes | · |
| `sitereviewer` | yes | · | · | · | yes | · |
| `siteteamlead` | · | yes | · | · | yes | yes |
| `specreviewer` | yes | · | · | · | yes | · |
| `teamlead` | · | yes | · | · | yes | yes |
| `teamrecon` | · | yes | · | · | yes | · |
| `tenderanalyst` | · | yes | · | · | · | · |
| `tenderassessor` | · | yes | · | · | yes | · |
| `tenderbid` | · | yes | yes | yes | yes | yes |
| `tenderlead` | · | yes | · | · | yes | yes |
| `tenderpricer` | · | yes | · | · | · | · |
| `tenderreviewer` | yes | · | · | · | yes | · |
| `tenderscout` | · | yes | · | · | yes | · |
| `tenderwriter` | · | · | yes | yes | yes | · |
| `tzrecon` | · | yes | · | · | · | · |

## Document index roles

The index uses the same whitelist. `owner` in `doc_register`, `agent` in `doc_link` and `doc_set_status` must be a member of the matching kind. `review → approved` additionally requires an agent from the `verdict` list. If `journal_roles.json` cannot be read, role-bound calls are refused and the role-free calls (`doc_list`, `doc_status`, `doc_verify`) keep working.

Roles are declared by the caller. The server checks membership, not identity.

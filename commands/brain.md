---
description: claudebrain memory (activity | process | flush | status | end | review | approve ID | reject ID | brief [--all] | handoff | plan | tasks [add TEXT | done ID] | undo [--list | --all | --dry-run | --force] | history QUERY | history --session ID | relink [KEY] | same | fork | sync [--status | --use FOLDER | --auto] | export [DIR] | import ZIP [--dry-run] | agents [family | version] | doctor | backup | prompt [--list | --use TITLE-OR-WORDS [-- extra text]] | off [30m|2h|1d] | on | project on|off | tray [--install])
---
!`"{{PY}}" -m claudebrain $ARGUMENTS`

If the output starts with `USE PROMPT:`, it is a prompt the user saved: treat everything after that first line as the user's request and carry it out now, with tools as needed.

If the output starts with `PICK PROMPT:`, show it to the user exactly as it is and ask which one to use. Do nothing else until they answer.

Otherwise show the command output above to the user exactly as it is. Do not run any tools and do not add commentary.

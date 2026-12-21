#!/bin/bash
# Status aggregation for accept.sh (sourced, not executed).
# accept_finish OUTDIR EXPECTED_COMMANDS
#   Appends the TALLY / EVIDENCE / ACCEPTSTATUS / ACCEPTDONE lines to OUTDIR/SUMMARY.txt and echoes the TALLY line.
#   Returns 0 only when every recorded command exited 0 AND the evidence is complete:
#   exactly EXPECTED_COMMANDS summary lines, a non-missing .argv/.exit/.out per command with an .exit
#   equal to the summary's, and an identity.out. Otherwise returns 1 (failed checks) or 2 (incomplete evidence).
accept_finish() {
  local L="$1" expected="$2" s="$1/SUMMARY.txt" n bad incomplete=0 line name rc
  n=$(grep -c 'exit=' "$s"); bad=$(grep 'exit=' "$s" | grep -vc 'exit=0 ')
  while IFS= read -r line; do
    name=${line%% exit=*}; rc=${line#*exit=}; rc=${rc%% *}
    if [ ! -f "$L/$name.argv" ] || [ ! -f "$L/$name.out" ] || [ ! -f "$L/$name.exit" ] \
       || [ "$(cat "$L/$name.exit" 2>/dev/null)" != "$rc" ]; then incomplete=1; fi
  done < <(grep 'exit=' "$s")
  [ "$n" -eq "$expected" ] || incomplete=1
  [ -s "$L/identity.out" ] || incomplete=1
  echo "TALLY commands=$n failing=$bad" | tee -a "$s"
  if [ "$incomplete" -eq 1 ]; then echo "EVIDENCE complete=no" >> "$s"; else echo "EVIDENCE complete=yes" >> "$s"; fi
  local status=0
  if [ "$incomplete" -eq 1 ]; then status=2; elif [ "$bad" -ne 0 ]; then status=1; fi
  case $status in 0) echo "ACCEPTSTATUS pass" >> "$s";; 1) echo "ACCEPTSTATUS fail" >> "$s";; *) echo "ACCEPTSTATUS incomplete" >> "$s";; esac
  echo ACCEPTDONE >> "$s"
  return $status
}

Real captures by the PM, 2026-12-24, Claude Code 2.1.357, `tmux capture-pane -p -e -J`, pane 120x40, tmux on Ubuntu 22.04. Account and host names replaced by lane01 and host01 (same place, other length); nothing else edited.
- S01 empty box. S02 idle after a reply. S03 idle, grey suggestion in the box (dim, ESC[2m). S04 typed text, never sent. S04b the same after several turns. S04c the first letters of a grey suggestion typed.
- S06 long typed text, wrapped. S07 pasted placeholder (the S06 text is still above it in the box). S08 busy just above an empty box, S08b busy, text streaming. S08h the words "esc to interrupt" in an old reply, more than 3 rows above an idle box.
- S09, S09b busy with a queued message. S10 permission dialog (refused afterwards), S10b after it. S11 folder trust (exited, not accepted). S12 slash popup. S13 shell mode. S14 raw shell. S15 one second after a submission.
Not as asked:
- S04 with a grey autocomplete suffix does not occur in this version: when the first letters of a suggestion are typed, the grey text disappears (S04c). The slash popup shows no suffix in the box either (S12).
- S09 is busy with a text reply, not with a tool run.
- "RGB grey" (the wanted second form of S02/S03) was not seen.

# The output on the terminal

A program in the box chooses parts of what normalbox writes, such as the
output of a build step and the error text of a command. A terminal obeys
the control characters and the control sequences in what it shows. For
example, a terminal that accepts OSC 52 writes the clipboard for such a
sequence. So normalbox changes what it writes to the terminal and to
`supervisor.log` in the ways that this file describes.

## The output of the commands of Docker

normalbox shows the output of some commands of Docker, such as the build
of the image. It removes the control characters and the control sequences
from that output. Only the following pass:

- The line feed, the carriage return and the tab.
- The sequences that a progress display needs. They set the colors
  (`CSI ... m`), move the cursor up, down and to a column (`CSI n A`,
  `CSI n B` and `CSI n G`), erase in the line of the cursor (`CSI n K`),
  and show and hide the cursor (`CSI ? 25 h` and `CSI ? 25 l`).

normalbox reads the output as UTF-8, and writes U+FFFD in place of the
bytes that are not UTF-8. After each command, normalbox resets the colors
of a terminal and shows its cursor.

A command that writes to a terminal still shows the progress display of a
terminal, because normalbox gives it a pty.

## The messages of normalbox

A message of normalbox shows a text that a program in the box chose, such
as a URL or the error text of a command, as a quoted string. The string
shows each control character in the escaped form of Python, such as
`\x1b`. Of a long text, the string holds only the first characters, and
then tells how many characters it leaves out.

## What normalbox does not change

normalbox does not change the output of the box that it saves to
`box.log` in the state directory of the workspace. A terminal that shows
the file obeys the control sequences in it.

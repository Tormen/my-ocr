# my-ocr

Makes scanned PDFs and pictures searchable from the shell, with **DEVONthink**'s
OCR (DEVONthink Pro 4 and its ABBYY FineReader add-on). Each document is
replaced in place by a searchable PDF; the original goes to the Trash.
**Together with [my-scan](../../sh/my-scan/) it is especially useful**: my-scan
receives the scanner's delivery and files the result, my-ocr is its unattended
OCR step. It works on its own just as well.

```sh
my-ocr scan.pdf                  # OCR in place; waits when another OCR is running
printf '%s\n' a.pdf b.png | my-ocr
my-ocr --file list.txt --move-failed-to ~/failed
```

What that OCR takes for a picture and leaves out -- a label on a dark box, a
business card, a photographed parcel, a QR code -- **macOS** itself reads in a
second pass, on this Mac.

Input may be **PDF, JPEG, PNG or TIFF**. A picture becomes a PDF of the same
name beside it (never over an existing one).

Apart from documents, `my-ocr clip` turns **screenshots in the clipboard into
text** ("Text from screenshots", below).

## What happens to one document

1. **Checks.** Skipped and left where they are: documents already OCRed (their
   PDF Producer contains `FineReader`; one without any text, or with a garbled one, is read again until
   macOS has seen it, too), PDFs that open with a password only (listed at the end),
   names matching `NO_OCR_FILENAME_PATTERNS`, folders, other file types, a file
   named twice. `--force` OCRs already-OCRed documents again. A PDF that opens
   for everybody but is protected against changes by its publisher -- a ticket, a
   manual -- is OCRed; the searchable PDF is no longer protected.
2. **A copy goes to DEVONthink** -- never the original; markings drawn over a
   PDF's pages (lines, highlights, stamps, filled fields) are made part of the
   page in it, as the OCR drops or garbles them -- into a group of
   its own, `/my-ocr` in the global Inbox. DEVONthink OCRs it, my-ocr exports
   the result and deletes DEVONthink's record again, and the working copies it
   leaves in the Trash.
3. **The result is checked** while the original is still untouched:
   - it parses as a PDF;
   - its page count is **not lower** than the input's (more is fine: the OCR
     may split a sheet it takes for two pages);
   - `qpdf --check` passes -- qpdf walks every object and stream, where
     `pdfinfo` reads only the page tree. Its exit is graded: 0 clean, 3
     warnings only, anything else damage.
4. **Pages with little or no text are read again** -- fewer than 400 characters
   -- by macOS (Vision: on this Mac, nothing leaves it). Its lines, where it
   read clearly more than the OCR did, and what the page's QR and bar codes
   *say* are laid over the page as invisible text, and the document passes the
   check of step 3 once more. A PDF with little text on *every* page is a
   picture: unless the OCR read more, it keeps its own pages, as the OCR's copy
   of one may be grey and coarse. A page lying on its side or on its head
   gets its text in reading order.
   So is a page whose text is **garbled**, however much there is of it: an
   OCRed one where less than 65% of the letters and digits stand in words (a
   drawing's title block lying on its side, read as level lines), or one stored
   as glyph numbers or in a private alphabet (`&RQWDFW` for "Contact": the PDF's
   font names no letters). Where macOS reads more words than the page has, its
   text takes that text's place -- the old one stays in the page, marked to be
   read as nothing (an empty `/ActualText`); Preview may still find it --, else
   the lines the page lacks are added. A code whose content no person reads -- a
   stamp's, some parcel services' -- adds nothing. If macOS hits its time
   limit, my-ocr retries the same pages once. If it still cannot read them,
   the run says so and keeps the text it already has from DEVONthink.
5. **It is marked**: my-ocr writes `FineReader (my-ocr: OCR by DEVONthink/ABBYY)`,
   or `... by DEVONthink/ABBYY and macOS)` when the second pass added text,
   or `(my-ocr: garbled pages read again by macOS)` when it had such pages,
   into the PDF Producer (DEVONthink leaves it empty). That mark is how
   my-scan, and every later run, knows the document is done. The tag is a qpdf
   JSON round trip -- the page content is copied through untouched -- and is
   checked again before it is installed.
6. **It takes the original's place.** The original is *copied* to the Trash
   first, then the result is renamed over it in one step. The document is
   never absent: a run killed in between leaves the original in place and a
   spare copy in the Trash. With `--keep-originals` the copy goes below
   `STATE_DIR/originals/` instead, at the path the document was called by, is
   compared with the original, and is never written over; one that cannot be
   kept leaves the document as it is (FAILED). The replacement keeps the original's permissions,
   timestamps and extended attributes (including Finder tags); so does a
   no-text PDF marked in place.

**A document that has text already** is OCRed only with `--force`, one with
garbled pages excepted: macOS reads those (3 to 8 s a page), steps 5 and 6
follow, and DEVONthink, which would draw every page anew, is not asked. The
mark says it was done, also when macOS found nothing its text had not: once.
A PDF nobody OCRed counts as garbled only for its glyph numbers -- a table
holds few words, and is what its author wrote.

Every document ends in exactly one of five outcomes, each reported:

| outcome | what it means | where the document is |
|---|---|---|
| OCRed | the searchable PDF is in place | where it was |
| read again | it had text, garbled on some pages: what macOS read there is in it, and each number of five digits or more (a serial, a part's) that only the old text had | where it was |
| no text | neither reader finds any -- a photograph, a blank page | a PDF original is **kept** and marked `FineReader (my-ocr: no text found by DEVONthink/ABBYY nor macOS -- original kept)`, so no later run OCRs it again; for a picture, the OCR's PDF |
| REFUSED | the result failed the check -- the original was NOT replaced; you get a notification | `--move-failed-to` / `MOVE_FAILED_TO`, else where it was; the result is in the Trash, named `<name>.my-ocr-result.pdf` |
| FAILED | DEVONthink could not OCR it; or it found no text and macOS could not read the pages again | the same; one that has its text, macOS failing on its garbled pages, stays where it was |

No text is not a failure: the checks are the evidence that the OCR ran
correctly, and a page with nothing on it is a finding about the document. It is
reported on a line of its own, so that "forty of forty found nothing" -- a
misconfigured OCR -- cannot hide in the success total.

## When DEVONthink gets stuck

- **One OCR at a time.** A `mkdir` mutex; a second run waits for its turn
  (`MUTEX_TIMEOUT`). Only an owner that is provably gone (`kill -0`) is broken,
  and never silently -- a long OCR is not a crashed one.
- **One retry.** DEVONthink gets `OCR_TIMEOUT` seconds per document. Then
  my-ocr quits it and hands it the same copy once more. A second time stops
  the run: that document counts as FAILED, the ones after it are not touched,
  and the exit code is 1.
- **When DEVONthink cannot be reached at all** -- the macOS Automation consent
  is missing, the app is gone -- the run stops at once and *nothing* is moved:
  every document is still where it was, to be retried.
- **One incident, one marker, a few mails.** `STUCK -- retrying`, then
  `STUCK -- gave up` or `RESOLVED`: a notification and a mail each (through
  `my-notify`), and one marker file on the Desktop holding the incident's
  timeline. When it resolves, the marker goes to the Trash.
- **Nothing is left behind.** Each run works in a folder of its own under
  `STATE_DIR` (copies only) and removes it; a run killed outright leaves one
  the next run removes. DEVONthink records a killed run left in `/my-ocr` are
  deleted by the next run -- that group only, never another record.

## Text from screenshots: `my-ocr clip`

For a text you can see but not select. `my-ocr clip start` watches the
clipboard: take a screenshot into it (Ctrl-Cmd-Shift-4), hear a sound, paste
the text. `my-ocr clip stop` ends it; `my-ocr clip` says whether it watches and
how many characters it has. The watch ends with the Submarine sound after
five minutes without a screenshot. Set `CLIP_IDLE_TIMEOUT` to change the
number of seconds. The clipboard keeps its last contents when the watch ends.

A text longer than its box: `my-ocr clip start --append`, then scroll and take
one screenshot after the other. **Let each one show the last whole line of the
one before.** my-ocr finds that line and adds only what follows it:

```
 screenshot 1          screenshot 2           the clipboard
 process mind ..       development worker ..  process mind ..
 development worker    issue sense ..         development worker ..
 (issue sense, cut)    feature gene ..        issue sense ..
                                              feature gene ..
```

A line cut by the edge of the box is taken from the screenshot that shows it
whole. A screenshot of what the text holds already adds nothing. If no line
matches, my-ocr plays Sosumi, adds the whole screenshot's text, and shows
`LINK NOT FOUND` with its number in `my-ocr clip`. Text may be missing before
the new part. A shared line read in two ways is marked `LINK DOUBTFUL` and
gets Basso. A picture without text stays in the clipboard and also gets Basso.

Take the text alone into the picture: a title or a button in it is read as
text, too. Lines are joined with one space.

macOS reads the screenshots on this Mac, without correcting words. Signs that
look alike (`0 O`, `1 l I`) can still be mixed up in a text that is not made of
words: about 4 % of the characters in a test with 12,100 random ones, none in a
text of 2001 characters made of words. DEVONthink was no more exact (2.9 %
against 2.8 % on the same 1914 random characters) and 15 times slower.

Only pictures are looked at. What else you copy is passed over by its type and
never read; neither text nor picture is stored or logged -- `STATE_DIR/clip`
holds the watch's pid, its mode and its counts. Until `stop`, though, every
picture you copy is replaced by its text, one that carries text or a file's name
beside it excepted. No window opens and no application loses the focus.

## Commands

```sh
my-ocr [OPTIONS] [FILES]    OCR them (the files from the command line, --file, else stdin)
my-ocr status               is an OCR running, on which document; DEVONthink and its settings; HEALTH
my-ocr reset [go]           clear what a killed run left: a mutex whose owner is gone, its work folder
my-ocr clip                 is it watching the clipboard, its counts, and how it is used
my-ocr clip start [--append]  each new screenshot in the clipboard becomes its text (--append: one long text)
my-ocr clip stop            stop watching; the text stays in the clipboard
my-ocr --version            the version, +N commits of my-ocr past its release commit, a build id
my-ocr --run-tests [FILTER] the built-in tests (TAP); DEVONthink is a stub
                            (--list and --titles FILE for my-rollout's commit gate)
my-ocr --test-mail          one alert (notification + mail) the way a STUCK alert goes
```

`status` is read-only: it takes no lock and never starts DEVONthink. It reads
DEVONthink's OCR settings from its preferences: languages, *Deskew* and *Page
orientation* (a box at its default has no key, so no key = on). `reset` shows
what it would do; `reset go` does it. A live run is never touched, and no
document is ever part of a reset -- my-ocr replaces one only in a single
rename.

stdin is read only when no file was named any other way: from a script, a
LaunchDaemon or ssh, stdin is an open pipe nobody writes to, and reading it
would block for ever while holding the OCR mutex.

## Configuration

`my-ocr --create-config` prints the default config; `--create-config <FILE>`
writes it (never over an existing file). The first found of `$MY_OCR_CONFIG`,
`--config <FILE>`, `$CONFIG_SEARCH_DIR/my-ocr.conf`, `$CONFIG_SEARCH_DIR/my-ocr`,
`~/.my-ocr.conf`, `/etc/my-ocr.conf`, `/usr/local/etc/my-ocr.conf` is read --
as `KEY="value"` lines, never run. The printed text IS the defaults, so a file
holding only the lines it changes is complete.

`/LINKS/default/site.conf`, when it exists, is read first -- the site's
values for every tool, as plain `KEY="value"` lines giving
`CONFIG_SEARCH_DIR` (searched as above) and `DATA_BASE_DIR` / `LOG_BASE_DIR`
(the bases of `STATE_DIR` and `LOGFILE` below, and of the FineReader engine's
state and log files). Without it: `/var/db`, `/var/log`, no search directory.
There but unreadable is an error, never the fallback.

| key | default | meaning |
|---|---|---|
| `MOVE_FAILED_TO` | `""` | where REFUSED and FAILED documents go; `""` = they stay put |
| `NO_OCR_FILENAME_PATTERNS` | `no-ocr-scan*` | file names never OCRed |
| `REVEAL_IN_FINDER` | `auto` | `auto` (runs started from a terminal), `always`, `never` |
| `OCR_TIMEOUT` | `600` | s DEVONthink gets for one document, before the one retry |
| `MUTEX_TIMEOUT` | `1800` | s a run waits for its turn |
| `CLIP_IDLE_TIMEOUT` | `300` | s without a screenshot before a clipboard watch ends |
| `STATE_DIR` | `$DATA_BASE_DIR/$USER/my-ocr` | the mutex and each run's work folder |
| `LOGFILE` / `LOG` | `$LOG_BASE_DIR/$USER/my-ocr.log` / `""` | the record of a run; `-l` keeps one for that run |
| `STUCK_MARKER_DIR` | `$HOME/Desktop` | where the STUCK marker lands |
| `NOTIFY_CMD` | `my-notify` | the command an alert leaves through: a name on the `PATH`, or a path |

Recognition languages and the auto-corrections are DEVONthink's own settings
(Settings > OCR); `status` shows them.

## The FineReader engine: `my-ocr-finereader`

`my-ocr-finereader.sh`, deployed as `my-ocr-finereader`, is the shell my-ocr
v1.1 that drove ABBYY FineReader Pro 12 through an Automator Folder Action
(`setup [go]`, `uninstall [go]`, `reset [go]`, `status`, its own
`--run-tests`; `my-ocr-finereader --help`). It is called directly.

What a site sets in its config (`my-ocr-finereader --create-config` prints
every key; searched like my-ocr's, as `my-ocr-finereader.conf`):

| key | default | meaning |
|---|---|---|
| `WORKFLOW_MY_OCR` | `/usr/local/bin/my-ocr-finereader` | the path the workflow calls it by -- where it is installed; `setup go` again after a change |
| `STATE_GROUP` | `""` | the group its state and log files are given; `""` = the system's |
| `NOTIFY_CMD` | `my-notify` | as above; a Folder Action has the system's `PATH` only, so a path when it is not found there |
| `TRASH_CMD` | `/usr/bin/trash` | moves a file to the Trash, called as `<it> -- <file>`; not executable = moved there by `mv` instead |
| `PDFINFO_CMD`, `PDFTOTEXT_CMD`, `QPDF_CMD`, `CONVERT_CMD` | under `/opt/homebrew/bin` | poppler, qpdf, ImageMagick |

Its files lie in three folders it makes on its first run:
`$DATA_BASE_DIR/$USER/my-ocr-finereader/` (each run's lists, the mutex),
`$DATA_BASE_DIR/my-ocr-finereader/` (shared by every user's run: the queue,
FineReader's pids, the flags) and `$LOG_BASE_DIR/$USER/my-ocr-finereader/`
(`run.log`, `AUTOMATOR.log`).

Where it works: on macOS 26 (2026-10-25: a review scan in 47 s). On
macOS 27 Automator drops FineReader's step while it runs -- the Intel
action loader fails building the step's interface -- so there it is DEVONthink
only. FineReader 12 is an Intel app, and Rosetta ends with macOS 28 (Apple,
support 102527): this engine has an end date, DEVONthink is the one that lasts.

**Its Automator workflow runs as a Folder Action -- never from a
LaunchDaemon.** `/usr/bin/automator` does not run a workflow itself: it hands
it to Automator Runner, a helper that exists only inside the user's GUI login
session. A job in `/Library/LaunchDaemons` runs in the system context --
`UserName` changes the user, not the session -- so there `automator` exits
255, "Couldn't communicate with a helper application", whatever the workflow
does (seen 2026-09-02, with a LaunchDaemon starting it). macOS
Folder Actions run in the session, which is why `setup` attaches the workflow
to `,ocr.in` that way. The same holds for any Automator job, e.g. a scan
pick-up.

## Requirements

- macOS with DEVONthink Pro 4 and its ABBYY FineReader OCR add-on (DEVONthink >
  Install Add-ons, per user). Without the add-on my-ocr refuses to start and
  touches nothing; `my-ocr status` shows it on its ADD-ON line. The first
  run asks for the macOS Automation consent to control DEVONthink -- answer it
  once at the Mac, or allow it in System Settings > Privacy & Security >
  Automation.
- `pdfinfo`, `pdftotext`, `pdftoppm` (poppler) and `qpdf`. my-ocr refuses to start without
  them: a result nothing has checked never replaces an original.
- `python3` 3.9 or later, standard library only.
- `my-notify`, for the alerts.

`my-ocr clip` needs macOS and `python3` alone.

## Learned

### 2027-01-01 13:39  #FROM:`osascript -l JavaScript` (macOS 27.0)

In a background login session, AppKit returned `nil` for both a named and a
unique pasteboard. A standalone `NSPasteboardItem` could store text and PNG data.
The clipboard test uses that item and a temporary file for clipboard changes
while running the watch and Vision OCR on generated PNGs.

### 2026-12-31 18:00  #FROM:`osascript -l JavaScript` (macOS 26.7.1)

- It answers within 0.05 s, but at times its process ends only 79 s and more
  later (three at once, all released at the same moment; cause unknown).
- Vision's language correction changes nothing on random characters (506 of
  12,100 wrong with it, 503 without) and can harm words: it read `foundation`
  as `fondation`, and right without.

So `clip` keeps one helper for the whole watch, never waits for one to end, and
reads without correction.

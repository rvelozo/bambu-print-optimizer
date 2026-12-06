# Slicer Optimizer

Make a Bambu Studio or Snapmaker Orca project faster, lighter, stronger, cheaper
or better looking, and see how each print setting changes your part. Every
number comes from slicing the project with the slicer itself, so what you see
is what the slicer would do.

Version 2.0 adds Snapmaker Orca (the Snapmaker U1's slicer) and a Colors tab
for models painted in several filaments: where each filament's plastic goes
(the part, the prime tower, supports), what color depth, core filament and
prime volume would save, measured by slicing, and a recommendation limited to
the values your own test prints have shown to look right.

You say what matters, for example "faster and lighter, but keep at least 90 %
of the strength". The tool picks the settings worth trying on that plate,
slices each one on its own to show what it does, combines the ones that help,
and recommends a result with the reason for every change. A table shows what
each setting did alone, so you learn which parameters actually move your part
and which don't.

It runs on your own computer as a small web app. Project files downloaded
from the internet are treated as untrusted: nothing in them is run or shown as
anything but text. Your project file is never
changed: variants are new files, byte for byte what was sliced.

Not affiliated with Bambu Lab or Snapmaker.

![The Optimize tab: what should improve on the left; on the right the recommended settings, each with what it did on its own, and the fastest and lightest alternatives](docs/images/optimize.png)

## What you can do

- **See what a file is tuned for.** Open any Bambu Studio project, for
  example one downloaded from MakerWorld, and the Overview tab slices it twice:
  as it is, and with its tuning put back to Bambu's default process for that
  printer. It tells you what the file is tuned for ("Tuned for speed: 38%
  faster than 0.20mm Standard @BBL P2S, quality 69% of the default's"), lists
  every setting it changes from the default (print-wide, per object, in
  modifier parts, and in the filament), and can measure what each of those
  settings does on its own. Supports, brim, prime tower and other settings
  that say how the model has to be printed stay as the file has them.
- **Optimize** a plate for what matters to you: print time, weight, strength
  (a proxy for flat parts), quality (a proxy from the toolpaths, below),
  filament cost, or headroom below the filament's flow limit. Set how much
  each one matters and any limits, and choose how long it may slice. You get
  a recommendation, the best alternative for each goal, and what each setting
  did on its own:

  ![Each setting's measured effect on print time and weight when changed alone](docs/images/settings-effects.png)

- **Compare** any two variants layer by layer: toolpaths at their real line
  widths, colored by feature, speed, flow or width; time per layer; flow
  against the filament's limit; where the time goes; a cross-section; 3D.

  ![The current settings and the recommended ones side by side on the same layer, colored by feature](docs/images/compare.png)

- **Try a change** by hand, or search combinations of settings you choose
  (Designer), with the Pareto front over your goals. Settings are picked by
  name from the same tabs and sections as Bambu Studio's Process settings:

  ![Choosing a setting from a dropdown arranged like Bambu Studio's Process tab, with each setting's current value](docs/images/setting-picker.png)

- **Spend less plastic on multi-color prints** (Colors tab). A painted model
  can put a third of its plastic into the prime tower, and every painted color
  runs to the middle of the part unless its depth is limited. The tab shows
  where each filament goes, explains each adjustment with a picture (the same
  layer as sliced now and with a color depth, drawn in the filaments' colors),
  slices this plate with each value on its own, then the best ones together.
  Values that save plastic but can spoil the look (a skin thin enough to let
  the core show through, too little priming) are only recommended after you
  record a test print that looked right. The tab makes that test plate from
  your project's own printer, process and filaments: upright columns, one per
  color depth, with bands of each color over the core.
- **Save** any variant as a new `.3mf` to open in the slicer. The app refuses
  to save over the project it was opened from, under any spelling of its name.
- **Log real prints** (time, weight, outcome) and see how far Bambu's
  estimates are from your printer.

Strength is a beam-theory proxy that ranks variants of the same flat part; it
doesn't predict breaking loads.

Quality is also a proxy, worked out from each slice's toolpaths and scored
against your current settings (100 % is as good as now). It has four aspects,
each counted by the share of the surface it covers:

- **Steps on slopes:** the stair-step height on sloped and curved sides, layer
  height times the sine of the slope from vertical.
- **Outer walls:** the speed they actually print at, after acceleration.
- **Over air:** the speed of walls that hang out a quarter of their width or
  more past the layer below, and of bridges over open space, compared class by
  class (a quarter to half of the width, half to three quarters, more).
  Bridges hidden inside the part don't count.
- **Top surface:** its speed, and the solid layers under it when there are
  fewer than now.

Layer lines on vertical walls aren't counted: thicker layers only cost quality
where the sides slope.

These are rules of thumb (slower and finer looks better), not measurements of
a print. Slopes and overhangs come from comparing each layer's walls with the
layer below. On test shapes they match the exact step height, and the overhang
speeds Bambu Studio itself chose (`tests/test_quality.py`). Print a test piece
before a batch.

The screenshots show [3DBenchy](https://www.3dbenchy.com) by Creative Tools,
the test model that ships with Bambu Studio, on a Bambu Lab P2S with Bambu PLA
Basic. `tools/readme_screenshots.py` retakes them.

## Requirements

- Bambu Studio (tested with 02.08.04.57 and 02.08.02.61) for Bambu Lab
  projects, Snapmaker Orca (tested with 2.4.2) for Snapmaker U1 projects. The
  app picks the slicer whose presets know the project's printer.
- Python 3.10 or newer. No other packages.
- macOS works out of the box. Windows and Linux need three settings (below)
  and haven't been tested yet; reports and fixes are welcome.

## Install and run

```bash
git clone https://github.com/rvelozo/bambu-print-optimizer.git
cd bambu-print-optimizer
./slicer-opt open
```

`open` starts the app in the background and opens it in your browser at
http://127.0.0.1:8765. Open a `.3mf` there (choose it, paste its path, or drop
it on the page), pick a plate, and start on the Optimize tab. The Quit button
stops the app. After an update (`git pull`), `open` restarts an app that's
still running the old code, unless it has slices waiting; then its pages ask
you to quit and open it again.

![The home page: open a project by choosing it, pasting its path or dropping it; recent projects below](docs/images/home.png)

"Remove from list" also stops slicing for that project; its waiting slices
continue when you open the file again.

To install the `slicer-opt` command instead of running it from the checkout:

```bash
pipx install .
```

### macOS app

```bash
macos/make-app.sh
```

builds `~/Applications/Slicer Optimizer.app`. Open it to get the app, drop
`.3mf` files on its icon, or choose it in Finder's Open With menu. It runs this
checkout, so rebuild it if you move the folder. The first time, macOS may ask
whether it can read files in Downloads or Documents.

### Windows and Linux

Tell the app where Bambu Studio is with three environment variables:

| Variable | What it is |
|---|---|
| `BAMBU_STUDIO_CLI` | The Bambu Studio executable, the one that accepts `--slice` |
| `BAMBU_STUDIO_PROFILES` | Bambu Studio's `resources/profiles` folder (its system presets) |
| `BAMBU_STUDIO_VERSION` | Its version, for example `02.08.04.57` (slices are cached per version) |

For Snapmaker Orca the same three are `SNAPMAKER_ORCA_CLI`, `SNAPMAKER_ORCA_PROFILES`
and `SNAPMAKER_ORCA_VERSION`.

Where these are depends on how Bambu Studio was installed; check your own
install. Typical places:

- **Windows:** the executable in the Bambu Studio install folder (for example
  `C:\Program Files\Bambu Studio`), with `resources\profiles` next to it. Run
  with `python -m slicer_optimizer open` if `./slicer-opt` doesn't run.
- **Linux AppImage:** extract it with `--appimage-extract`; the executable and
  `resources/profiles` are inside `squashfs-root`. For Flatpak, point
  `BAMBU_STUDIO_CLI` at a small script that runs the Flatpak with its arguments.

On these systems the Open and Save dialogs aren't available: paste paths
instead, or drop files on the page.

The app keeps its data in `~/.local/share`, `~/.cache` and `~/.local/state`
on Linux (or the XDG folders), and in `%LOCALAPPDATA%\slicer-optimizer` on
Windows. `SLICER_OPT_DATA`, `SLICER_OPT_CACHE` and `SLICER_OPT_LOG` move them.

## Keyboard

Every view works without a mouse. The tabs, the plate list and the choice
buttons take the arrow keys. Focus a chart and Left / Right read one layer at a
time under it (Enter opens that layer). Focus a layer pane to step through
layers with Up / Down, pan with Shift and the arrows and zoom with + and −. The
Designer lists its candidates as a table you can pick from, and Section gives
its widths and gaps as text.

## How it measures

- **Real slices.** Each candidate is your project with the changed settings,
  sliced by Bambu Studio's command line. Time, weight and time per feature come
  from the slicer's own report. Results are cached by the exact file, plate and
  Bambu Studio version, so asking again costs nothing.
- **One Bambu Studio version at a time.** Another version slices the same file
  to other times (seconds on a plate), so each run records the version that
  measured it and is only compared with runs of that version. After an update
  or a downgrade, the current settings are sliced again on their own; older
  runs are hidden, with a button to re-measure them.
- **Noise.** Some plates slice to slightly different times when sliced twice
  (seconds on a 4-hour plate). The current settings are sliced twice, and
  changes smaller than that noise, or than 0.2 %, count as no change.
- **Settings that do nothing.** When a change has no effect, the tool slices
  more variants to tell why: another setting blocking it (a minimum shell
  thickness overriding the shell count, for example), Bambu Studio ignoring it
  per object, or no effect on that plate at all.
- **The default for a printer** is the process preset Bambu Studio picks for
  it (`default_print_profile` in its printer preset). A file's changes come
  from Bambu Studio's own record in the project (`different_settings_to_system`),
  plus per-object and per-part overrides; presets are read from the Bambu
  Studio app, each inheriting within its vendor's folder, and settings no
  preset names take Bambu's built-in defaults.
- **Previews and time per layer** come from the G-code, through a port of Bambu
  Studio's own time estimator. It matches the slicer's totals to within 0.004 %,
  per feature to 0.03 %, on single- and multi-color plates.
- **Snapmaker Orca projects** are sliced the way the Snapmaker Orca window
  slices them: the window brings a project's settings up to date with the
  installed presets before slicing, and the command line doesn't, so the app
  passes it the same presets (`--uptodate`) and gets the window's numbers
  (a painted owl: 441.70 g and 28h45m09s in the window, the same within the
  slicer's run-to-run noise from the app; 462.24 g as the command line slices
  the file as it is). Times and grams come from the G-code's own totals; the
  split by feature, which Snapmaker Orca doesn't report, comes from the time
  model, which gives its total to the second on the U1.
- **Where the plastic goes** is counted from the toolpaths: each filament's
  volume in the part, on the prime tower and in supports, times its density.
  The totals match the slicer's per-filament grams. The paint is read from the
  `.3mf` without slicing, so the tab knows which filament covers what share of
  the surface and which layers have several colors.

## Command line

The app's features are also commands:

```bash
./slicer-opt info PROJECT.3mf [--key SETTING ...]
./slicer-opt check PROJECT.3mf [--rules RULES.json] [--slice]
./slicer-opt slice PROJECT.3mf [--plate N]
./slicer-opt try PROJECT.3mf --plate N --set KEY=VALUE [--set ...] [--each] [--save NEW.3mf]
./slicer-opt search PROJECT.3mf --plate N --knob KEY=V1,V2 [--knob ...] [--each] [--weights time_s=5,grams=3,stiffness=3]
./slicer-opt analyze PROJECT.3mf [--plate N]
./slicer-opt open [PROJECT.3mf ...] [--port 8765]
./slicer-opt serve [PROJECT.3mf] [--port 8765]
./slicer-opt log PROJECT.3mf --plate N --time 2h10m [--weight 129.5] [--outcome ok|partial|failed] [--issue ...] [--test]
./slicer-opt prints PROJECT.3mf
./slicer-opt cache [--prune [--days 30]] [--dry-run] [--clear]
```

- **info** lists plates, objects, per-object and per-part overrides, each
  object's filament, and the settings changed from Bambu's system presets.
  `--key` shows where a setting's value comes from.
- **check** applies rules from `PROJECT.rules.json` or `slicer-rules.json`
  next to the project, for example
  `{"require": {"enable_support": "0"}, "forbid_features": ["Support"]}`.
  `--slice` also slices and checks the forbidden features.
- **slice** shows time, weight, where the time goes, and supports, per plate.
- **try** changes settings on one plate (per object by default, `--print-wide`
  for the whole project) and compares with the current settings; `--save`
  writes the variant and a `.provenance.json` with what changed.
- **search** slices combinations of values and prints the Pareto front for
  the goals in `--weights` (`time_s`, `grams`, `cost`, `stiffness`,
  `near_cap_s`), with `--max-time` and `--min-stiffness` limits.
- **analyze** checks the time model against Bambu Studio per plate and lists
  the slowest layers and the time spent at the filament's flow limit.
- **open** starts the app in the background if needed and opens projects in
  the browser; **serve** runs it in the terminal instead. One copy of the app
  runs per data folder.
- **log** and **prints** record real prints and compare them with Bambu's
  estimates, per printer and filament.
- **cache** shows the slice cache's size per Bambu Studio version, and how much
  of it runs use. `--prune` removes other versions' slices, unused slices older
  than `--days` and folders left by stopped slices (`--dry-run` lists them);
  `--clear` removes every cached slice (`--dry-run` lists what it would
  remove); it refuses while the app is running.

## Data and privacy

Everything stays on your computer. The app listens only on 127.0.0.1 and has
no login, so don't expose it to a network. It reads your `.3mf` files and
never writes to them. A file dropped on the page is copied into the app's data
folder. The pages load nothing from the internet: three.js and the Barlow fonts
are bundled with the app, and the pages are served with a policy that allows no
other source, so the app also works offline. Test print results
are kept in `calibration.json` in the data folder, for every project.

Snapmaker Orca's command line starts a Sentry crash-reporting session each
time it slices, tagged with its version and a machine id (its source code, and
the `sentry_init` lines in its log, show this). In its source, log reports are
sent only with the privacy consent given in the Snapmaker Orca app. This app
runs the slicer as it comes and changes neither.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

Integration tests slice reference projects with the installed Bambu Studio and
check the time model against what it reports, and changes against numbers
measured with 02.08.04.57 and 02.08.02.61; they run when `SLICER_OPT_V7` (and
`SLICER_OPT_V6_DIR`, `SLICER_OPT_CIRCLE` for a multi-color project) point at
them and skip otherwise. Snapmaker Orca's run when `SLICER_OPT_OWL` (a painted
owl for the U1) and `SLICER_OPT_COLUMNS` (the column test plate made from it)
point at them. `SLICER_OPT_SLOW=1` adds the slow plates. Paths like
these can go in a git-ignored `.env.local` at the repository root, one
`NAME=value` per line. The tests slice into their own cache
(`slicer-optimizer-tests` next to the app's), never the app's.

## License

GNU Affero General Public License v3 (see `LICENSE`). The time estimator in
`slicer_optimizer/gcode.py` is a port of `GCodeProcessor.cpp` from
[Bambu Studio](https://github.com/bambulab/BambuStudio), and the preview uses
Bambu Studio's feature colors; Bambu Studio is AGPL-3.0, so this project is too.

Bundled in `slicer_optimizer/web/vendor/`: [three.js](https://threejs.org) 0.160.0
(MIT, `three/LICENSE`) and the [Barlow](https://github.com/jpt/barlow) fonts,
Latin subsets (SIL Open Font License 1.1, `fonts/OFL.txt`).

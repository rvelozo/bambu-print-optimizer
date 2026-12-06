# Slicer Optimizer (package `slicer_optimizer`, command `slicer-opt`)

Measures Bambu Studio print settings with the real slicer: reads a `.3mf`
project, applies setting changes to a copy, slices it with the Bambu Studio CLI,
and reports time, weight and time by feature against the current settings. The
plan for the whole tool (designer, previews, phases P1–P5) is `docs/plan.md`.
All five phases of the plan are built: P1 command-line core, P2 time model and web app, P3 designer, P4 section/seams/3D, P5 print log and calibration.

Reference project: a set of silica gel drawer panels (a flat lid, two rails and
a grid panel, "v7"; an earlier "v6" version too), printed on a Bambu Lab P2S
with Bambu Studio 02.08.04.57, later 02.08.02.61, on macOS. Numbers below called
"the v7 lid / rails / panel" were measured on it. The integration tests use it
when `SLICER_OPT_V7` (and `SLICER_OPT_V6_DIR`, `SLICER_OPT_CIRCLE` for a
multi-filament project) point at copies; otherwise they skip.

## Rules for working here

- Every number shown to the user comes from the real slicer or is labelled as
  an estimate. Never present a guessed effect as a measurement.
- Never write to the user's project file. Variants are new files, and a saved
  variant is byte-for-byte the file that was sliced. The check is
  `paths.same_file`, not a comparison of paths: on macOS `Lid.3mf` and
  `lid.3mf` are one file.
- Text from a project file is never trusted on the page: every string is
  escaped where it is inserted (`shared.js` `esc`), colors are kept only as
  `#RRGGBB` / `#RRGGBBAA` (`fmt.safe_color`, `safeColor`), and the server's
  Content-Security-Policy allows no inline script. Verified 2026-12-06 with
  projects carrying markup in a setting value, custom G-code (the slicer's
  error text and a feature name) and a filament color.
- A change that has no effect gets a diagnosis (ignored per object vs no effect
  at all), never silence.

## Layout

| Path | What |
|---|---|
| `slicer_optimizer/project3mf.py` | Read/write print-wide (`Metadata/project_settings.config`, JSON) and per-object (`Metadata/model_settings.config`, XML) settings |
| `slicer_optimizer/presets.py` | System presets from the app bundle (`Contents/Resources/profiles/<vendor>/<kind>/*.json`, resolved through `inherits`) |
| `slicer_optimizer/paths.py` | Where Bambu Studio and the app's folders are per OS; `BAMBU_STUDIO_CLI/PROFILES/VERSION` and `SLICER_OPT_DATA/CACHE/LOG` override |
| `slicer_optimizer/slicers.py` | The two slicers (Bambu Studio, Snapmaker Orca): where each is, its tag, which one a project belongs to |
| `slicer_optimizer/slicing.py` | CLI runner and cache (`paths.cache_dir()`), one slice at a time per machine; was `bambu.py` before 2.0 |
| `slicer_optimizer/rebase.py` | Snapmaker projects sliced as the app opens them: `--uptodate` with flattened system presets |
| `slicer_optimizer/snapmaker_option_kinds.json` | Which settings a Snapmaker process / filament / printer preset holds (from its source; `tools/extract_option_kinds.py`) |
| `slicer_optimizer/stores.py` | The app's JSON files: an unreadable one is moved aside as `<name>.bad-<date>` and the app starts with an empty one; writes replace the file in one step |
| `slicer_optimizer/rules.py` | Project rules from `<project>.rules.json` or `slicer-rules.json` next to the project |
| `slicer_optimizer/trial.py` | Try changes on a plate, diagnose no-effect changes, save variants with provenance |
| `slicer_optimizer/gcode.py` | G-code parser and a port of Bambu Studio's time estimator (GCodeProcessor.cpp, tags v02.08.04.57 and v02.09.02.62) |
| `slicer_optimizer/layers.py` | Per-layer summaries and binary toolpaths for the browser, cached next to each slice; each segment carries its tool (VERSION 14), and `analysis["filaments"]` says where each filament's plastic goes (part / prime tower / supports / other lines such as priming, skirt and brim / the purge between colors, `flush_g`), per layer as `visits` in print order; the JSON is written last and in one step, a damaged pair is rebuilt, and a build removes the folder's older `analysis-v*` / `layers-v*` files |
| `slicer_optimizer/server.py` | Local web app (stdlib http.server): `Hub` (known and open projects, one shared `Worker`), `App` (one project file, its runs), routes |
| `slicer_optimizer/launcher.py` | `slicer-opt open`: find or start the app in the background, open files in it, show them in the browser |
| `macos/` | `make-app.sh` builds the "Slicer Optimizer" launcher app (AppleScript applet, 3mf Open With, icon from `render_icon.py`) |
| `slicer_optimizer/web/` | Frontend: vanilla ES modules (app, layer view, charts, designer, section, 3D, prints, multicolor = the Colors tab; `shared.js` holds escaping, `safeColor`, formats and the keyboard helpers every tab uses), no build step; `tests/test_web.py` runs `tests/web/*.mjs` with node when it is installed |
| `slicer_optimizer/web/vendor/` | Bundled third-party files, unchanged: three.js 0.160.0 (`three.module.js`, `addons/controls/OrbitControls.js`, MIT) and Barlow / Barlow Semi Condensed, Latin and Latin Extended woff2 from Google Fonts (`fonts.css`, OFL); the pages load nothing from another host |
| `slicer_optimizer/catalog.json` | Goals and the settings the designer can search, with values and plain-language notes |
| `slicer_optimizer/metrics.py` | Goal metrics per run (time, weight, cost, stiffness proxy, time at the flow cap) |
| `slicer_optimizer/overview.py` | What a file is tuned for: its differences from the printer's default process (print-wide, objects, parts, filaments), the default rebuilt as a "reference" run, one-setting "revert" runs, the verdict |
| `slicer_optimizer/paint.py` | Reads painted triangles (`paint_color`, the slicer's TriangleSelector encoding) from the 3MF without slicing: area per filament on sides / tops / bottoms, layers per color, predicted tool changes, base candidates; cached per file |
| `slicer_optimizer/multicolor.py` | Server side of the Colors tab: paint read in a background thread (`GET paint`); `ColorPlans` (`colorplans.json`): candidates per color knob, each sliced alone, then the best tested values together ("proven") and the best whatever the tests say ("any"); a plan's choice is kept with a signature of what it was made from (`choice_sig`: test records, the current settings' run, each candidate's run and numbers) and is made again when that changes; it never chooses while the paint is being read, the current settings are being sliced again, or one of its runs waits or was measured by another slicer version; routes `colors`, `calibration`, `testplate` |
| `slicer_optimizer/calibration.py` | Test-print records (`DATA/calibration.json`, one file for every project): color depth per color over a core filament, prime volume per filament, per printer; `floor` = smallest good value with no failure at or above it |
| `slicer_optimizer/testplate.py` | The color test plate: upright elliptical columns (one per depth, 0–3 mm, own `mmu_segmented_region_max_width`), a height zone per tested color, bands 8/2/1 mm wide, tick lines counting mm; the project's own `project_settings.config`; deterministic bytes |
| `slicer_optimizer/quality.py` | Quality proxy from the toolpaths (steps on slopes, outer wall speed, speed over air, top surface), and its score against the current settings |
| `slicer_optimizer/search.py` | Sensitivity and grid candidates, Pareto front, weighted-Chebyshev pick |
| `slicer_optimizer/designer.py` | Server side of the designer: searches whose candidates are ordinary runs |
| `slicer_optimizer/optimize.py` | Goal-first optimizer: picks settings from the catalog by goal and by the plate's features, measures each alone, combines what helped within a slicing budget, recommends (stages advance in a hub thread) |
| `slicer_optimizer/section.py` | Cross-sections through the toolpaths: spans, gaps, second moment of area |
| `slicer_optimizer/prints.py` | Print log per project and time/weight calibration per printer and filament |
| `slicer_optimizer/cli.py` | `slicer-opt info / check / slice / try / search / analyze / serve / open / log / prints / cache` |
| `tests/` | Unit tests (synthetic project) and integration tests (real CLI, real files) |
| `spike/` | Throwaway scripts from the planning spike (G-code parser, layer crops, lid sweep) |

Run: `./slicer-opt <command>` (no install needed; stdlib only, Python ≥ 3.10).
Tests: `python3 -m unittest discover -s tests -t .`; add `SLICER_OPT_SLOW=1` to
include the panel plates (~1.5 min each). Tests slice into their own cache
(`tests/__init__.py` sets `SLICER_OPT_CACHE` to `slicer-optimizer-tests` next to
the app's before slicing is imported) and check baselines with
`check_time_model` (the model against the slice's result.json), never against
one version's absolute times. `ServerApi` drops the panel baseline unless SLOW:
on a cold cache every trial waited behind its two slices (300 s timeout).

## The app (server.py)

- Pages: `/` home (recent projects, open), `/p/<id>/` a project. API:
  `/api/projects[...]` (list, open by path, `pick` = macOS Open dialog,
  `upload` = dropped file, thumbnail, DELETE = hide from the list),
  `/api/p/<id>/...` (everything per project), `/api/health`, `/api/quit`.
- Project id = sha1 of the resolved path, first 16 hex; its data folder is
  `DATA/projects/<id>/` (`project.json`, `runs.json`, `searches.json`,
  `prints.json`). Dropped files are copied to `DATA/uploads/<sha12>/`.
- `App.load()` reads the file once into `Project(path, data=bytes)`; slices and
  builds use that snapshot. Every run and search carries `source_sha`; only
  the loaded version's are shown, queued ones of other versions are cancelled.
- `Hub._create` registers an App before `load()` queues its runs: the shared
  worker looks runs up through the hub (a test covers this race).
- `DATA/server.lock` (flock) keeps one server per data folder; it holds
  `{"pid", "port"}` for `slicer-opt open`.
- The listen backlog is 128 (`_Server`). Responses are HTTP/1.0, one
  connection each, and the project page asks for 15 files at once: with the
  stdlib's backlog of 5 the kernel reset 191 of 390 requests in 30 such
  bursts, and a page that loses a module loses a tab or never starts.
- Every request needs Host 127.0.0.1/localhost/[::1] with the app's port, and a
  non-GET with an Origin header needs the app's own origin (403 otherwise). A
  request body must be `application/json` (415): a text/plain one is a "simple"
  request another site can send without a preflight. `slicer-opt open` sends
  no Origin; bodyless POSTs (Stop, Continue, Quit) need no Content-Type.
- A 500 logs its traceback to stderr, which `slicer-opt open` points at
  `paths.log_file()`. A run removed while it slices stays removed
  (`Runs.update` ignores unknown ids); the worker can't die on its bookkeeping.
- Saving a run as a .3mf pins it and records `saved_as`: Prints lists search
  runs only when pinned or saved.
- Every run records `bambu_studio`, the version that sliced it (runs from
  before 2026-10-23: their cache folder's suffix, `server.studio_of`), and so
  do print-log entries. Another version slices the same bytes to other times
  (v7 rails: 5017.74 s with 02.08.04.57, 5001.77 s with 02.08.02.61, above the
  10 s threshold), so `Runs.measured_now` hides done runs of another version
  from `current()` and from every comparison (`goals_of`, `quality_of`,
  `baseline()`, designer and optimizer counts as `other_version`, Overview).
  `App.load`, and `sync_version` on each runs poll and hub tick, re-queue only
  the baselines (priority 0); the runs poll's `other_version` note offers
  "Re-measure N runs" (POST `remeasure`, priority 2, with an estimate from their
  recorded slice and analysis times). An unfinished optimization re-queues its
  own other-version candidates.
- A `METRICS_VERSION` (or layers) bump recomputes from the run's own folder
  (`App._own_slice` → `slicing.load_result`: result.json, meta.json, the G-code):
  no build, no slice. Only a run whose folder is gone, or of another version,
  is sliced again.
- `server.CODE` is a fingerprint of the package's *.py and *.json at import
  (~1 ms; web/ is read per request, so it doesn't count). `/api/health` returns
  it with `busy` (runs waiting or slicing); the runs and projects polls return
  `stale` (the code on disk changed), shown in `#banner` on both pages.
  `launcher.ensure_running` quits a stale app that isn't busy (POST quit, wait
  for server.lock) and starts it again on the same port; a busy one keeps
  running (a restart would slice from zero). For apps from before this,
  `busy` comes from `/api/projects`' `waiting`.
- `slicer-opt cache` reports per version, used by runs or not (every project's
  runs.json, `server.referenced_slices`). `--prune` removes other versions'
  slices, unused ones older than `--days` (30) and work-* older than 1 h, and
  refuses while an app with other code runs (old code would list and re-slice
  the removed runs).
- Every answer carries a Content-Security-Policy whose script hash is read
  from web/index.html's import map (every source is `'self'`: nothing is loaded
  from another host), plus nosniff, X-Frame-Options DENY and
  Referrer-Policy no-referrer. A per-project route answers 503 while the
  project's file is still being read (the page retries). DELETE on a project
  closes and hides it: its queued runs wait until the file is opened again.
  SIGTERM cleans up like Quit. `/api/health` also returns `package`, and
  `slicer-opt open` restarts only an app started from its own copy.
- runs.json, project.json, prints.json, the searches, optimizations, color
  plans and calibration.json are read and written through `stores.py`.
- System presets are kept per slicer for as long as `Slicer.stamp()` holds
  (version variable, Info.plist, presets folder; looked at once a second at
  most). `slice_bytes` holds the one-at-a-time lock from its second look in
  the cache until the folder is in place; a cache hit only touches the
  folder's `used` marker.
- Native dialogs run `osascript` from the server (arguments after `--`, so a
  file name can't be read as script). The dialog window opens at
  window layer 8, above app windows (measured with CGWindowList), but focus
  stays in the browser until it's clicked. Quitting stops a running slice
  and leaves it queued for the next start.

## Bambu Studio facts (verified 2026-10-12, 02.08.04.57)

- `--slice N --outputdir DIR file.3mf` slices plate N (plate N = `plater_id` N)
  and writes `result.json` (`total_predication`, `main_predication`,
  `filaments[].total_used_g`, `feature_type_times`) and `plate_N.gcode`.
- Any CLI run, even `--help`, writes `result.json` into the working directory.
  Run it from a scratch folder.
- `--export-png` renders the model only (no toolpaths) and refuses to run
  together with `--slice`.
- The line "Invalid T command (T65535)" in the log is harmless.
- Repeat slices of the same bytes: lid and rails identical every time; the v7
  panel's time varied 14230.56–14244.35 s over four runs (Travel/Undefined
  move most; grams identical). With 02.08.02.61 (2026-10-23): lid 8663.40 s
  four times and rails 5001.77 / 5001.77 / 5001.70 / 5001.77 s on a quiet
  machine, but while other slices ran at the same time the lid's two baseline
  slices differed by 2.74 s and the rails' by 2.88 s (4998.89 / 5001.77). `slicing.py` keeps every real slice as a sample,
  trials slice the baseline twice, and differences inside the measured noise
  (3× the spread, at least 0.2 % of the time) count as no change.
- `project_settings.config` re-serializes byte-for-byte as
  `json.dumps(cfg, indent=4, ensure_ascii=False) + "\n"`.
- `different_settings_to_system` is a list: [process keys, one entry per
  filament slot, printer keys], each a `;`-joined sorted list.
- Per-object overrides are `<metadata key=... value=.../>` lines in the
  object's header, in alphabetical order after `name`. Vector values look like
  `80%,nil,nil`.
- A per-object `initial_layer_infill_speed` is silently ignored; it only works
  print-wide.
- `top_shell_thickness` is a minimum that `top_shell_layers` can't go below (0
  turns it off); same for the bottom pair. On the v7 lid (1 mm, 0.2 mm layers)
  top shells 5 → 3 alone changes nothing; with thickness 0 too it saves 19m39s
  and 25.30 g. `trial.BLOCKERS` lists these pairs and the tool tests them.
- The G-code header's "total filament volume [cm^3]" is actually mm³.
- Presets inherit within their vendor folder: `fdm_process_common`,
  `fdm_filament_common` and `fdm_machine_common` exist under a dozen vendors
  with different values (`presets.resolve` used Anker's until 2026-10-17).
- `--load-settings`/`--load-filaments` load a preset file without what it
  inherits; everything else comes out as built-in defaults (0.20mm Standard
  @BBL P2S exported with 0.4 mm lines and 4 top shells instead of 0.42 and 5).
  `presets.standalone()` folds the parents in first.
- Exporting a model with no presets at all writes Bambu's built-in defaults
  (PrintConfig.cpp), 555 settings: `slicing.builtin_defaults()`, cached per
  version. System presets don't name every setting (`top_one_wall_type`,
  `internal_solid_infill_pattern`, ...), and those take these values.
- `different_settings_to_system` is exact: on four GUI-saved projects the
  print-wide differences from the resolved preset (plus built-in defaults)
  were the recorded keys, no more and no fewer. Comparing values directly is
  not: GUI-saved P2S projects all have travel 1000 mm/s where every preset
  file says 600, and Bambu doesn't count it as a change.
- The machine preset's `default_print_profile` names the printer's default
  process ("0.20mm Standard @BBL P2S", "0.30mm Standard @BBL P2S 0.6 nozzle").

## Snapmaker Orca facts (verified 2026-12-03/04, 2.4.2 on macOS)

- Same flags as Bambu Studio (`--slice N --outputdir DIR file.3mf`) plus `--datadir`;
  `slicing.py` gives it a folder of the app's own so the user's settings are never read
  or written. It writes `plate_N.gcode` without `--export-3mf`; a missing plate exits 254
  ("invalid plate id"). No `result.json` on macOS (`record_exit_reson` is Linux-only and
  has no predictions): totals come from the G-code's end (`; estimated printing time
  (normal mode) = 1d 4h 45m 9s`, `; filament used [g] = a, b, ...` one per slot,
  `; total filament change = N` is the prime tower's count, `; total layers count`),
  stored as the `measured` record in meta.json.
- The app re-bases a project when it opens it: system presets (named by `inherits_group`,
  renamed presets via `renamed_from`) plus the built-in defaults of keys no preset names,
  except the keys in `different_settings_to_system`. The CLI does the same only with
  `--uptodate --uptodate-settings "machine;process" --uptodate-filaments "f1;..."` and
  files named exactly as the project names them (it checks); without them it looks in
  `profiles/BBL/*_full/` and changes nothing. `update_full_config` overwrites every key in
  the files, so each file holds only its own kind of key (`snapmaker_option_kinds.json`)
  and each filament file carries the slot's color. Owl (saved by 2.4.0): as the file has
  it 462.24 g / 1d 5h 35m 19s; the app 441.70 g / 1d 4h 45m 9s; re-based CLI 441.70–442.02 g
  / 1d 4h 45m 7s–41s over four runs (tree supports vary run to run).
- `overhang_totally_speed` (and `smooth_coefficient`, `silent_mode`, `filament_load_time`,
  `filament_unload_time`) are in `handle_legacy`'s ignore list: a value in a file is
  dropped and the built-in default applies (10 for that speed).
- Per-variant lists have two entries (`printer_flow_support` standard, high_flow);
  `nozzle_volume_type` picks the active one.
- Its estimator differs from Bambu's in ways `gcode.py` follows when the G-code says
  "; generated by": per-axis (PrusaSlicer) jerk junction, extra time added to the oldest
  queued move and dropped with fewer than two queued, `machine_tool_change_time` per
  change (5 s on the U1; the first change from tool 0 usually lands with an empty queue
  and costs nothing), Klipper `SET_VELOCITY_LIMIT ACCEL=` for print and travel, travel
  limited by the extruding maximum, the centripetal limit at the printing acceleration.
  Matches the header to the second: column plate 4855.34 s vs 4855, owl 103,540.15 vs
  103,541 (single-precision sums; the exact sum is 97 s higher).
- Every run of its command line starts a session with Snapmaker's crash reporter (Sentry,
  tagged with a machine id), as the app does; log reports are gated by the app's privacy
  consent.
- A preset that isn't installed leaves that kind of setting as the file has it,
  and the slice says so (`SliceResult.rebase_missing`, shown on the run). The command
  line takes the filament presets all together or not at all (`uptodate_filaments size 3
  not equal to filament_count 4`); verified 2026-12-06 on a column plate: one unknown
  filament of four gave 5044 s / 23.08 g against 4855 s / 22.50 g.
- `Project.used(key)` is the value sliced (`rebase.Rebased`): of the 590 settings in that
  plate's G-code settings block, 83 differ from the file and 2 from `used()`
  (`extruder_colour`, `print_settings_id`). Current values shown or compared come from it.
- A slicer ended by a signal the app didn't send reads "crashed while slicing", not
  "was stopped".
- Its bundle also has a `BBL` vendor folder: a project is Snapmaker's only when Bambu
  Studio lacks the printer and Snapmaker's own `Snapmaker` folder has it.

## Colors tab notes (verified 2026-12-04)

- The tab registers when the project has two or more filaments; Snapmaker
  projects open on it (Overview, Optimize and Designer stay Bambu-only).
- Color knobs (`catalog.json` `color_knobs`, merged into `search.KNOBS` so
  labels work) never enter Optimize or Designer. `@base_filament` is the
  object's `extruder` metadata, changed only where it already exists, refused
  when a part sets its own (`project3mf._check_base_filament`).
- An object that sets a color knob itself (a test plate's columns) is changed
  per object (`context()["per_object"]`): a print-wide value doesn't reach it.
- Values below the filaments' `filament_minimal_purge_on_wipe_tower` are left
  out with that reason (the slicer would use the minimum instead).
- The core filament is measured at the probe depth (2 mm, or the file's own)
  and joins a combination only with that depth chosen and only if it saves
  more than that depth alone. The owl's white core (321.57 g at 2 mm) loses to
  brown (307.00 g).
- A color depth is proven per color over the core it is painted on (`paint` result
  `by_object`, `context()["pairs"]`); a plate of objects with different cores needs
  each pair. A prime volume needs every filament the plate prints with, cores included.
- The core filament and its depth are a pair that goes by the core's own proof (the
  other colors over the new core at that depth). Interlocking joins only if it saves
  more than its depth alone. When the file already limits the depth, that depth is the
  probe depth and "the depth alone" is the current settings.
- The test plate's prime volume is a recorded change (`Project.build`): without the
  entry in `different_settings_to_system` Snapmaker Orca slices the preset's value
  (22.50 g, tower 8.80 g at "20", the same as at 45; recorded: 18.65 g, tower 4.95 g).
  Values below the filaments' minimal purge are refused, for the plate and for records.
  The plate is never saved over the project it was made from.
- Stopping or deleting a search, optimization or plan cancels a waiting slice only
  when nothing else still running waits for it (`designer.needed_elsewhere`).
- For Bambu Studio projects the tab sits after "Where the time goes".
- Tool changes come from the toolpaths (`analysis["filaments"]["tool_changes"]`): Snapmaker
  Orca writes `; total filament change` only with a prime tower, and a towerless 4-head plate
  read 0 instead of 688 (verified 2026-12-06). The count equals the slicer's where it writes one.
- Manual filament changes (M600 / PAUSE) are noted by the parser (`analysis["pauses"]`: layer,
  height, head) and each filament's plastic after the first one is `after_pause_g`: a head can
  get another spool there. The note typed in the slicer's layer ruler comes from
  `Metadata/custom_gcode_per_layer.xml` (`Project.pause_notes`). Grams, colors and test records
  still go by the project's filament list.
- Every measured value can be compared and saved, not only the recommended one.
- Estimates use `analysis["build_s"]` (G-code reading time kept with the
  analysis since 2026-12-04); an analysis loaded from an older cache reports
  only its load time, so the per-slice estimate is low for it.
- The generated test plate equals the hand-made column plate of 2026-12-03
  mesh for mesh; from the owl's own settings it slices through the app to
  4855 s (1h20m55s), 22.50 g, 80 tool changes, filament 1 4.47 g
  (`tests/test_testplate.py`).

## Time model notes

`gcode.py` follows Bambu's estimator, not PrusaSlicer's: vector-jerk junctions,
centripetal speed limit for direction changes under ~29°, arcs as single
blocks along tangents (the arc's safe speed and E axis speed carry over from the
previous move; an extruding arc's toolpath is its chords), travel booked as
"Undefined" except in custom G-code, dwells
(G4, M400 S) added to the next queued block and dropped when fewer than two
blocks are queued (so the end G-code's 2 × M400 S180 never count), G29 adds
`machine_prepare_compensation_time` only inside `M622 J1`, the first `T<n>`
adds `machine_load_filament_time` as "Flush". If a new Bambu version changes
the estimate, diff GCodeProcessor.cpp between tags first.

Multi-filament (AMS) plates, checked on custom-mv473g59-ge-circle-15cm.3mf
(plates with 3 and 2 filaments): every comment line starting `;V` is a command
for the estimator, so `;VG1 E… F…` (de-retract and the virtual flush between
`; VFLUSH_START` and `; VFLUSH_END`) is timed like a G1 move and its F is modal;
`SYNC T<s>` adds s seconds as Flush (another `R` value: any role); `FLUSH_START`
and `VFLUSH_START` switch the role to Flush until their END tag. The header's
`total filament length/weight` and `filament:` lines list one value per
filament used, and the length includes flushed filament, so it no longer equals
the G1 extrusion. With 02.08.02.61 (2026-10-23) plate 1's Top surface reads
0.264 s (0.032 %) under Bambu's on two fresh slices (total within 0.003 %), just
over the tests' 0.03 % per feature: not explained yet (the v7 plates match).

Bambu adds each block's time up as a single-precision float. Up to 02.08 the
total was a single-precision sum too (`TimeMachine::time`, a float), which lost
short blocks next to a large total: 6 s of a 3.5 h plate of short arcs. From
02.09 on the total is a double; the sums per feature and per move type are still
floats (26 s of the v7 panel's outer walls). `Analysis.bambu_total_s` follows the
version in the G-code header and matches result.json to 0.004 %
(`time_by_feature(bambu=True)` to 0.03 %); on 02.09.02.62 the v7 lid reads −0.001 s
and the rails +0.000 s against the slicer. The exact sums (`total_s`,
`time_by_feature()`) are what the views use.

Projects not saved by the Bambu Studio window exist: the ge-circle file
(generated, dated 2024-01-01) has no plate thumbnails and writes
model_settings.config on one line, with extruders on modifier parts.
`_set_object_setting` edits <metadata> elements wherever the line breaks are;
an override written there slices the same as the print-wide value.

## Quality proxy notes (verified 2026-10-13)

- `quality.measure()` runs inside `layers.build()` for Bambu Studio G-code
  (Snapmaker Orca plates are stored with `quality: None`: no view reads it there,
  and it was 30 of the owl's 70 s per analysis), so it's in every Bambu analysis
  and run's metrics (`metrics["quality"]`). The goal value is relative: the
  server scores each run against its plate's current-settings run when it's
  read (`App.goals_of`, `quality.score`), so it is never stored in `goals`.
- Slopes and overhangs come from each layer's outer walls against the layer
  below's. Test shapes sliced by Bambu (`tests/test_quality.py`): steps match
  layer height × sin(slope) to 0.5 µm; walls over air fall in the class whose
  overhang speed Bambu used (30°: 25–50 % at 50 mm/s, 45°: 50–75 % at 30,
  60°: 75–100 % at 10), 100 % of the length.
- The material side of a wall comes from the same layer's inner walls and
  infill (wall direction isn't consistent: 80–100 % of outer wall length has
  the material on the right, never all of it). Thin features with nothing
  beside them use the share of the line's width with nothing printed below.
- The first layer is inset by elephant foot compensation, so comparisons start
  at layer 3; a one-layer offset is a ledge, not a slope.
- On a lattice (the v7 panel's grid) about half of what measures 75–100 %
  over air prints at Bambu's 50–75 % speed, so every overhang speed is tried
  when any wall hangs over air (`"needs": "@overhangs"`).
- Speeds over air are compared overhang class by class (and bridges apart):
  thicker layers push the same overhang into a steeper class that Bambu prints
  slower, and a plain mean speed read that as a better finish (+23 % "over
  air" on 3DBenchy at 0.28 mm, cancelling the bigger slope steps). The top
  surface counts solid layers, not mm, for the same kind of reason: 0.12 mm
  layers with a 0.6 mm minimum gave a thinner but more-layered top.
- Bambu tags a thick bridge with the bridge line's height (0.4 mm in a 0.2 mm
  layer), and a layer's last LAYER_HEIGHT tag can be that one.
  `Analysis.layer_heights()` leaves bridge lines out; `layers.build` uses it
  for each layer's `h` (the stiffness proxy read 86.1 % instead of 83.8 % on
  the v7 lid with 2 top shells before this). Ironing is tagged
  `; LAYER_HEIGHT: 0.0075` and covers the whole top, so it's left out too
  (with ironing_type=top the lid's top layer read 0.0075 mm and its stiffness
  73.3 % instead of 94.6 %).

## Stiffness proxy notes (verified 2026-10-23, 02.08.02.61)

- `metrics.stiffness_proxy`: each slab layer's material fraction is its
  extruded volume over `outline_mm2` x h, capped at 1. `layers.outline_areas`
  takes the outer wall loops (Outer wall plus Overhang wall stretches that
  chain on), holes by even-odd nesting, plus half the line width along each
  loop (the walls are centre lines). Solid layers read 1.011 (lid), 1.00-1.02
  (rails), 0.95-1.00 (panel); a thick bridge layer reads 1.4.
- The earlier reference (median of the densest half of the slab's layers)
  was a sparse layer itself wherever most layers have sparse infill: the
  rails (72 of 80 layers) read 88.2 / 82.2 / 79.0 % at 5 / 15 / 25 % infill,
  and the optimizer called 5 % infill stronger. Now 48.9 / 55.1 / 59.2 %. Lid:
  94.75 / 95.21 / 96.04 (was 94.16 / 94.60 / 95.40). Counting layers with any
  sparse infill doesn't tell a plate from a block: 8 of the lid's 11 slab
  layers have some (its front bar).
- G2/G3 arcs (arc fitting, on in Bambu's default process; the v7 file turns
  it off) are timed as one block and recorded as equal chords within
  `gcode.ARC_CHORD_MM` (5 µm) of the arc, sharing its extrusion and its time.
  The same plates sliced with arc fitting on and off read the same stiffness
  (v7 lid 95.21 %, rails 55.05 %, ge-circle plates 32.13 / 83.87 %) and
  outlines within 0.05 % per layer, and the extrusion adds up to the header.
  Before the chords, arc-fitted loops had gaps and the proxy read None.
  `optimize.measurable` drops a goal the baseline can't measure from the
  weights, or nothing would be picked.
- The panel's grid: the coarse layers' 1938 openings are holes in the outline
  (layers 1-4 read 0.94-0.98). The fine bars over them are Outer wall and
  Overhang wall lines over air and read 1.39-1.41, like a thick bridge layer.

- Only the part's own plastic and footprint count (`part_mm3`, `part_bbox`):
  supports, prime tower, skirt, brim and priming lines are left out. Plates with
  none of those read as before (lid 95.21 %, rails 55.05 %, ge-circle 32.13 /
  83.87 %); the column plate went from 87.01 to 62.39 % and the owl from 85.92
  to 49.16 %.

## Per-variant values

Process speeds are lists with one entry per extruder variant (P2S:
`print_extruder_variant` = Standard, High Flow, E3D High Flow); the active one
is "<extruder_type> <nozzle_volume_type>" (index 0 here). Filament lists have
slots × variants entries. `Project.active(value, key)` and `Project.filament_value()`
resolve them (give the key: a filament list with one entry per slot is otherwise
read as per-variant when both counts match); compare values through them, never through the raw list.

# ApuExport Documentation

`ApuExport` auto-detects the input type and exports Thermo RAW, Bruker timsTOF `.d`, and SCIEX WIFF data to summary files, `.ms1/.ms2`, mzML, and MGF.

Supported inputs:

```text
Thermo RAW       .raw file
Bruker timsTOF   .d directory
SCIEX WIFF       .wiff file
```

Supported outputs:

```text
--summary       <input_stem>.summary.txt and <input_stem>.summary.json
--export-ms     <input_stem>.ms1 and <input_stem>.ms2
--export-mzml   <input_stem>.mzML
--export-mgf    <input_stem>.mgf
```

## Command Line

Packaged executable:

```powershell
ApuExport.exe --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --summary
ApuExport.exe --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --export-ms
ApuExport.exe --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --export-mzml
ApuExport.exe --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --export-mgf
ApuExport.exe --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --summary --export-ms --export-mzml --export-mgf
```

Python source:

```powershell
python apu_export.py --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --summary
python apu_export.py --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --export-ms
python apu_export.py --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --export-mzml
python apu_export.py --input <file.raw|sample.d|sample.wiff> --output-dir <out_dir> --export-mgf
```

Common options:

```text
--input                  Required input path.
--output-dir             Optional output directory. Default: input parent directory.
--workers                Worker processes for --export-ms, --export-mzml, and --export-mgf. Default: 1.
--mz-decimals            Decimal places for exported text peak m/z values. Default: 5.
--intensity-decimals     Decimal places for exported text peak intensity values. Default: 1.
```

## Source To Output Matrix

| Input | Summary | `.ms1/.ms2` | mzML | MGF |
| --- | --- | --- | --- | --- |
| Thermo `.raw` | Yes | MS1 and MS2 scans | MS1 and MS2 scans | MS2 scans only |
| Bruker `.d` | Yes | MS1 frames and MS2 windows | MS1 frames and MS2 windows | MS2 windows only |
| SCIEX `.wiff` | Yes | MS1 and MS2 experiment/cycle spectra | MS1 and MS2 experiment/cycle spectra | MS2 experiment/cycle spectra only |

Per-peak text columns:

```text
Thermo RAW .ms1/.ms2     m/z intensity
Bruker .d .ms1/.ms2      m/z intensity inv_ion_mobility
SCIEX WIFF .ms1/.ms2     m/z intensity
MGF for all sources      m/z intensity
```

Bruker `.d` mzML keeps the raw inverse reduced ion mobility array. RAW and WIFF mzML write m/z and intensity arrays only.

MGF has no standard per-peak ion mobility array. Use mzML when Bruker `.d` ion mobility must be retained.

Retention time is normalized to seconds in all exported peak formats:

```text
.ms1/.ms2   I RetTime
mzML        scan start time, unit=second
MGF         RTINSECONDS
```

Thermo RAW and SCIEX WIFF APIs expose retention time in minutes, so ApuExport converts them by `* 60`. Bruker `.d` `Frames.Time` is already stored in seconds and is written as-is.

## Export Flow

The executable uses one automatic source branch:

```text
--input .raw   -> ThermoRaw loader   -> RAW summary / RAW MS / RAW mzML / RAW MGF
--input .d     -> BrukerD loader     -> .d summary / .d MS / .d mzML / .d MGF
--input .wiff  -> WiffFile loader    -> WIFF summary / WIFF MS / WIFF mzML / WIFF MGF
```

When an export starts, the program prints one clear start line before plan/progress output:

```text
Exporting MS1/MS2 files...
Exporting mzML files...
Exporting MGF files...
```

Then it prints progress for plan building and worker completion.

## Multiprocessing

`--workers > 1` uses multiple worker processes for all three peak export modes:

```text
--export-ms
--export-mzml
--export-mgf
```

The main process builds an acquisition-order export plan, splits it into chunks, starts worker processes, and merges temporary part files by chunk id. Final output order is intended to stay identical to single-worker output.

Implementation pattern:

```text
1. Build export plan in acquisition order.
2. Split plan into worker chunks.
3. Each worker opens the vendor reader independently.
4. Each worker writes a temporary part file.
5. Main process merges parts in chunk order.
6. Temporary directory is removed.
```

## Code Organization

The source file is organized by responsibility:

```text
Vendor loaders:
  ThermoRaw
  BrukerD
  WiffFile

Summary writers:
  write_summary / build_raw_summary
  write_d_summary / build_d_summary
  write_wiff_summary / build_wiff_summary

Text MS exports:
  export_ms          RAW -> .ms1/.ms2
  export_d_ms        .d  -> .ms1/.ms2
  export_wiff_ms     WIFF -> .ms1/.ms2

mzML exports:
  export_raw_mzml
  export_d_mzml
  export_wiff_mzml

MGF exports:
  export_raw_mgf
  export_d_mgf
  export_wiff_mgf

CLI dispatch:
  input_kind
  main
```

The public `export_*` wrappers print the start message and choose single-process or multi-process execution. The lower-level `*_single`, `*_parallel`, `*_worker`, and `_write_*` functions do the actual format-specific work.

## `.ms1/.ms2` Details

### Thermo RAW

RAW `.ms1/.ms2` export reads centroid peaks through Thermo RawFileReader.

MS1 records:

```text
S scan scan
I NativeID
I NumberOfPeaks
I RetTime
I BPI
I TIC
I IonInjectionTime
I InstrumentType
peak lines: m/z intensity
```

MS2 records:

```text
S scan scan precursor_mz
I NativeID
I NumberOfPeaks
I RetTime
I BPI
I TIC
I IonInjectionTime
I ActivationType
I InstrumentType
I PrecursorScan
I ActivationCenter
I IsolationWidth
I MonoisotopicMz
Z charge precursor_mh
peak lines: m/z intensity
```

### Bruker `.d`

`.d` `.ms1/.ms2` export reads frames from `analysis.tdf` plus peaks from `analysis.tdf_bin` through the Bruker reader.

MS1 output is one record per MS1 frame. MS2 output is one record per DIA/PASEF window, not just one record per frame.

Peak lines:

```text
m/z intensity inv_ion_mobility
```

Frame-level statistics such as `NumberOfPeaks`, `BPI`, `TIC`, and `IonMobilityBins` are written from recorded frame metadata. They are not recalculated in the current default export.

### SCIEX WIFF

WIFF `.ms1/.ms2` export reads SCIEX ClearCore2 `GetMassSpectrum()` arrays for each experiment/cycle.

The global scan number is:

```text
cycle_index * experiment_count + experiment_index + 1
```

This keeps ZT Scan / SWATH-style files in acquisition order when one MS1 experiment is followed by many MS2 experiments in each cycle.

Peak lines:

```text
m/z intensity
```

TIC/BPI/BPM are not directly exposed as per-spectrum header fields by the ClearCore2 API used here and are not calculated for WIFF summary.

## mzML Details

mzML export writes standard mzML 1.1 XML with binary arrays.

Source behavior:

```text
RAW     all MS1 and MS2 scans
.d      all MS1 frames and MS2 DIA/PASEF windows
WIFF    all MS1 and MS2 experiment/cycle spectra
```

RAW MS2 precursor m/z is read from scan filter / trailer metadata. `.d` MS2 precursor m/z is the DIA/PASEF window isolation center. WIFF MS2 precursor m/z is read from ClearCore2 `ParentMZ` when available.

Bruker `.d` mzML writes:

```text
m/z array
intensity array
raw inverse reduced ion mobility array
```

RAW and WIFF mzML write:

```text
m/z array
intensity array
```

WIFF retention time is read from ClearCore2 `StartRT`. The API value is in minutes; ApuExport writes `.ms1/.ms2`, mzML, and MGF retention time in seconds.

## MGF Details

MGF export writes MS/MS spectra only.

Source behavior:

```text
RAW     one BEGIN IONS block per MS2 scan
.d      one BEGIN IONS block per MS2 DIA/PASEF window
WIFF    one BEGIN IONS block per MS2 experiment/cycle spectrum
```

MGF peak lines:

```text
m/z intensity
```

MGF metadata includes source-specific identifiers such as scan number, frame/window, or WIFF experiment/cycle. WIFF MGF also writes precursor m/z from `ParentMZ`, retention time in seconds, and collision energy when ClearCore2 exposes it.

## Summary JSON Common Rules

The JSON is intended for programs, local LLM tools, and downstream pipelines. The text summary is a compact human-readable view.

Every summary contains:

```text
schema.name
schema.version
schema.source_type
input
```

`schema.source_type` determines the remaining layout:

```text
thermo_raw  Thermo RAW summary
bruker_tdf  Bruker timsTOF .d summary
sciex_wiff  SCIEX WIFF summary
```

## Thermo RAW Summary Layout

Top-level layout:

```json
{
  "schema": {},
  "input": {},
  "summary": {},
  "run": {},
  "sample": {},
  "instrument": {},
  "scan_events": {},
  "representative_scans": {}
}
```

Important sections:

```text
summary                 fast file-level overview
run                     file header and run header counts
sample                  sample and autosampler metadata
instrument              instrument names and method text
scan_events             scan filter / MS order groups across all scans
representative_scans    first MS1 and first MS2 scan metadata
```

`representative_scans.*.trailer_extra` is usually the best RAW source for scan-level instrument settings:

```text
AGC Target
Ion Injection Time (ms)
Max. Ion Time (ms)
HCD Energy
MS2 Isolation Width
FT Resolution
Micro Scan Count
Number of Peaks
FAIMS CV
Scan Event
```

The JSON stores status/error/tune counts only. It does not expand full status logs, error logs, or tune data by default.

## Bruker `.d` Summary Layout

Top-level layout:

```json
{
  "schema": {},
  "input": {},
  "files": {},
  "global_metadata": {},
  "frames": {},
  "dia": {},
  "method_parameters": {},
  "representative_frames": {},
  "logs": {},
  "tables": {}
}
```

Important sections:

```text
global_metadata          curated acquisition and instrument metadata
frames.overview          frame counts, RT range, intensity and timing fields
dia.windows              DIA/PASEF isolation windows
method_parameters        curated acquisition method settings
representative_frames    first MS1 and first MS2 frame metadata
logs                     error-log row counts and records only when present
tables.row_counts        SQLite table row counts
```

Bruker `.d` does not expose Thermo-style trailer fields named `AGC Target` or `Ion Injection Time`. `AccumulationTime` is the closest frame-level timing analogue.

Low-level diagnostic blobs and large calibration dumps are intentionally not written in the compact summary.

## SCIEX WIFF Summary Layout

Top-level layout:

```json
{
  "schema": {},
  "input": {},
  "summary": {},
  "sample": {},
  "experiments": [],
  "representative_spectra": {}
}
```

Important sections:

```text
summary                  sample count, instrument, experiment counts, cycle count
input.sidecar_files      detected .wiff.scan/.wiff.quant/.wiff2/etc.
sample.custom_fields     user/custom method fields
experiments              compact one-record-per-experiment overview
representative_spectra   first MS1 and first MS2 spectrum metadata
```

Important ZT/SWATH method values are exposed through `sample.custom_fields` when present:

```text
Is ZT Scan
Q1 Start Mass (Da)
Q1 Stop Mass (Da)
Q1 High Energy Scan Speed (Da/sec)
Q1 Transmission Window Width (Da)
Encoded Window Width (Da)
Constant Window Width
```

`experiments` is intentionally compact. Full experiment metadata is expanded only for the representative MS1 and MS2 experiments.

## LLM Reading Guide

For Thermo RAW:

```text
File overview:
  summary

DIA/DDA scan structure:
  scan_events.counts

AGC, injection time, HCD, FAIMS, isolation width:
  representative_scans.ms1.trailer_extra
  representative_scans.ms2.trailer_extra

Original sample/method path:
  sample.sample_information

Instrument method text:
  instrument.methods[].lines
```

For Bruker `.d`:

```text
File overview:
  global_metadata
  frames.overview

DIA/PASEF windows:
  dia.windows

Accumulation/ramp timing:
  frames.overview.AccumulationTime
  frames.overview.RampTime
  representative_frames.*.frame

Method settings:
  method_parameters

SQLite sanity check:
  tables.row_counts
```

For SCIEX WIFF:

```text
File overview:
  summary

ZT/SWATH method fields:
  sample.custom_fields

MS1/MS2 experiment layout:
  experiments

Representative spectrum details:
  representative_spectra.ms1
  representative_spectra.ms2
```

## Stability Notes

Stable:

```text
Top-level section names
schema.source_type
RAW summary / scan_events / representative_scans base fields
.d global_metadata / frames / dia / method_parameters / representative_frames base fields
WIFF summary / experiments / representative_spectra base fields
```

Passthrough or vendor-dependent:

```text
Thermo run/sample/instrument/trailer fields
Bruker global metadata keys
Bruker method parameter keys
Bruker table row-count names
SCIEX custom field names
```

Vendor-dependent fields may vary by instrument model, acquisition software, method, and file version.

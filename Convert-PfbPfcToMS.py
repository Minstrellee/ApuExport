"""Convert one pParse PFB/PFC pair to text MS1 and MS2 spectra."""

import argparse
from contextlib import ExitStack, closing
from pathlib import Path
import time

from MSData import CDataPack
from MSFunctionCommon import CFunctionSpectrumExport
from MSFunctionPParse import CFunctionPParseReader
from MSSystem import IO_SUFFIX_MS1, IO_SUFFIX_MS2, MASS_PROTON


def write_spectrum(handle, spectrum, upper_charge, scan_width):
    scan = str(spectrum.scan).zfill(scan_width)
    scan_line = f"S\t{scan}\t{scan}"
    count, bpi, bpm, tic = CFunctionSpectrumExport.sequencePeakStats(spectrum.mzs, spectrum.intensities)
    fields = [
        ("NumberOfPeaks", count),
        ("RetTime", spectrum.rt_seconds),
        ("BPI", bpi),
        ("BPM", bpm),
        ("TIC", tic),
        ("IonInjectionTime", spectrum.ion_injection_time),
        ("InstrumentType", spectrum.instrument_type),
    ]
    charge_line = ""
    if spectrum.ms_level == 2:
        mono_mz = spectrum.precursor_mz if (spectrum.precursor_mz or 0) > 0 else None
        center = spectrum.activation_center if (spectrum.activation_center or 0) > 0 else None
        precursor_mz = mono_mz if mono_mz is not None else center
        scan_line += f"\t{precursor_mz if precursor_mz is not None else ''}"
        fields.extend([
            ("PrecursorScan", spectrum.precursor_scan or None),
            ("ActivationType", spectrum.activation_type),
            ("ActivationCenter", center),
            ("IsolationWidth", spectrum.isolation_width),
            ("MonoisotopicMz", mono_mz),
            ("NCE", spectrum.nce),
            ("LowerCharge", spectrum.charge or None),
            ("UpperCharge", upper_charge or None),
        ])
        # MH+ requires both a single charge and a monoisotopic mass.
        charge = spectrum.charge
        if charge > 0 and charge == upper_charge and mono_mz is not None:
            mh_plus = mono_mz * charge - (charge - 1) * MASS_PROTON
            charge_line = f"Z\t{charge}\t{mh_plus}\n"
    handle.write(scan_line + "\n")
    handle.writelines(f"I\t{name}\t{value}\n" for name, value in fields if value is not None)
    handle.write(charge_line)
    # Re-reading the text as float64 restores the original peak values.
    handle.write("".join(f"{mz!r} {intensity!r}\n" for mz, intensity in zip(spectrum.mzs, spectrum.intensities)))


def convert(path_pfc, path_pfb, output_dir):
    path_pfc = path_pfc.expanduser().resolve()
    output_dir = output_dir.expanduser().resolve() if output_dir is not None else path_pfc.parent
    reader = CFunctionPParseReader(CDataPack())
    reader.open(path_pfc, pfb_path=path_pfb, read_candidates=False)
    levels = sorted({row["ms_level"] for row in reader.rows})
    suffixes = {1: IO_SUFFIX_MS1, 2: IO_SUFFIX_MS2}
    outputs = {level: output_dir / (path_pfc.stem + suffixes[level]) for level in levels}
    for path in outputs.values():
        if path.exists():
            raise FileExistsError(f"Output already exists: {path}")
    output_dir.mkdir(parents=True, exist_ok=True)
    counts = dict.fromkeys(outputs, 0)
    created = []
    try:
        with ExitStack() as stack:
            handles = {}
            for level, path in outputs.items():
                handles[level] = stack.enter_context(path.open("x", encoding="utf-8", newline="\n"))
                created.append(path)
                handles[level].write(
                    f"H\tExtractor\tApuExport\nH\tSource file\t{path_pfc.name}\n"
                    "H\tDataType\tCentroided\nH\tRetTimeUnit\tseconds\n"
                )
            spectra = stack.enter_context(closing(reader.iterSpectra(progress=False)))
            total = reader.spectrum_count
            report_every = (total + 9) // 10
            for index, (row, spectrum) in enumerate(zip(reader.rows, spectra, strict=True), start=1):
                level = spectrum.ms_level
                write_spectrum(handles[level], spectrum, row["upper_charge"], reader.width)
                counts[level] += 1
                if index % report_every == 0 or index == total:
                    print(f"[ApuExport] Converted {index:,}/{total:,} scans", flush=True)
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return outputs, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path, help="pParse scan metadata file (.pfc)")
    source.add_argument("pfc", type=Path, nargs="?", help="Positional alias for --input")
    parser.add_argument("--pfb", type=Path, help="Peak file, defaults to the same-name .pfb beside the .pfc")
    parser.add_argument("--output-dir", "--out-dir", type=Path, help="Output directory, defaults to the .pfc directory")
    args = parser.parse_args()
    started = time.perf_counter()
    try:
        outputs, counts = convert(args.input or args.pfc, args.pfb, args.output_dir)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"[ApuExport] ERROR: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "[ApuExport] Conversion cancelled.\n")
    for level, path in outputs.items():
        print(f"[ApuExport] MS{level}: {path} ({counts[level]:,} scans)")
    print(f"[ApuExport] Completed in {time.perf_counter() - started:.2f} s.")


if __name__ == "__main__":
    main()

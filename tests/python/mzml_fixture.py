"""A minimal, self-generated mzML file for tests that must use the real pymzML reader.

The file is generated rather than committed: a real acquisition is third-party data and
would dwarf the suite, while the contract under test is only the API shape pymzML
produces for a standard mzML document.

Attributes must use double quotes. pymzML locates spectra by scanning the raw bytes with
``SPECTRUM_ID_PATTERN_SIMPLE`` (``id="..."``), so a single-quoted id makes
``Reader.__init__`` raise ``AttributeError: 'NoneType' object has no attribute 'group'``.
"""

from __future__ import annotations

import base64
import pathlib
import struct
from typing import Any, Sequence

#: Accessions from the mzML controlled vocabulary, spelled out so the fixture stays
#: readable without a CV file at hand.
_MS_LEVEL = "MS:1000511"
_SCAN_START_TIME = "MS:1000016"
_MZ_ARRAY = "MS:1000514"
_INTENSITY_ARRAY = "MS:1000515"
_FLOAT64 = "MS:1000523"
_NO_COMPRESSION = "MS:1000576"
_ISOLATION_TARGET = "MS:1000827"
_SELECTED_ION_MZ = "MS:1000744"


def _encode(values: Sequence[float]) -> str:
    """Little-endian float64, base64, uncompressed — the ``binary`` payload."""

    return base64.b64encode(struct.pack("<" + "d" * len(values), *values)).decode("ascii")


def _binary_array(accession: str, name: str, unit_name: str, values: Sequence[float]) -> str:
    payload = _encode(values)
    return f"""
          <binaryDataArray encodedLength="{len(payload)}">
            <cvParam cvRef="MS" accession="{accession}" name="{name}" unitCvRef="MS" unitAccession="MS:1000040" unitName="{unit_name}"/>
            <cvParam cvRef="MS" accession="{_FLOAT64}" name="64-bit float"/>
            <cvParam cvRef="MS" accession="{_NO_COMPRESSION}" name="no compression"/>
            <binary>{payload}</binary>
          </binaryDataArray>"""


def _precursor(mz: float) -> str:
    return f"""
        <precursorList count="1">
          <precursor>
            <isolationWindow>
              <cvParam cvRef="MS" accession="{_ISOLATION_TARGET}" name="isolation window target m/z" value="{mz}" unitCvRef="MS" unitAccession="MS:1000040" unitName="m/z"/>
            </isolationWindow>
            <selectedIonList count="1">
              <selectedIon>
                <cvParam cvRef="MS" accession="{_SELECTED_ION_MZ}" name="selected ion m/z" value="{mz}" unitCvRef="MS" unitAccession="MS:1000040" unitName="m/z"/>
              </selectedIon>
            </selectedIonList>
          </precursor>
        </precursorList>"""


def _spectrum(index: int, scan: dict[str, Any]) -> str:
    unit = scan.get("unit", "minute")
    level = scan.get("level", 1)
    mz = scan["mz"]
    intensity = scan["intensity"]
    precursor = scan.get("precursor")
    return f"""
      <spectrum id="scan={index + 1}" index="{index}" defaultArrayLength="{len(mz)}">
        <cvParam cvRef="MS" accession="{_MS_LEVEL}" name="ms level" value="{level}"/>
        <scanList count="1">
          <scan>
            <cvParam cvRef="MS" accession="{_SCAN_START_TIME}" name="scan start time" value="{scan["rt"]}" unitCvRef="UO" unitAccession="UO:0000031" unitName="{unit}"/>
          </scan>
        </scanList>
        {_precursor(precursor) if precursor is not None else ""}
        <binaryDataArrayList count="2">{_binary_array(_MZ_ARRAY, "m/z array", "m/z", mz)}{_binary_array(_INTENSITY_ARRAY, "intensity array", "number of detector counts", intensity)}
        </binaryDataArrayList>
      </spectrum>"""


def write_minimal_mzml(path: pathlib.Path, scans: Sequence[dict[str, Any]]) -> pathlib.Path:
    """Write ``scans`` as a standard mzML file at ``path`` and return ``path``.

    Each scan is a mapping with ``rt`` (number), optional ``unit`` (default ``"minute"``),
    optional ``level`` (default 1), ``mz`` and ``intensity`` (equal-length sequences of
    numbers), and optional ``precursor`` (m/z of the selected ion).
    """

    spectra = "".join(_spectrum(index, scan) for index, scan in enumerate(scans))
    document = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<mzML xmlns="http://psi.hupo.org/ms/mzml" version="1.1.0">\n'
        '  <run id="run1">\n'
        f'    <spectrumList count="{len(scans)}">{spectra}\n'
        "    </spectrumList>\n"
        "  </run>\n"
        "</mzML>\n"
    )
    path.write_text(document, encoding="utf-8")
    return path
